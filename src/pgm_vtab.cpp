#include "pgm_vtab.hpp"
#include "lookup_batch.hpp"
#include "radix_binary.hpp"

#ifdef PGM_VTAB_LOADABLE_EXT
#include "sqlite3ext.h"
SQLITE_EXTENSION_INIT1
#endif

#include <algorithm>
#include <charconv>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <iterator>
#include <limits>
#include <memory>
#include <mutex>
#include <string>
#include <unordered_map>
#include <vector>

namespace {

// Index constraint bitmask encoded in sqlite3_index_info::idxNum
constexpr int kPlanFullScan = 0;
constexpr int kPlanEq       = 1 << 0;
constexpr int kPlanGe       = 1 << 1;
constexpr int kPlanGt       = 1 << 2;
constexpr int kPlanLe       = 1 << 3;
constexpr int kPlanLt       = 1 << 4;
constexpr int kPlanBatch    = 1 << 5;

enum class EstimateMode { Legacy, Fixed, Histogram, Pgm };

struct PgmVtab {
    sqlite3_vtab base;
    std::string table_name;
    std::shared_ptr<const Dataset> dataset;
    std::unique_ptr<SearchStrategy> strategy;
    const int64_t* keys_ptr = nullptr;
    const int64_t* vals_ptr = nullptr;
    const double* lats_ptr = nullptr;
    const double* lons_ptr = nullptr;
    size_t num_rows = 0;
    bool is_osm = false;
    bool batch = false;
    EstimateMode estimator = EstimateMode::Legacy;
    size_t histogram_stride = 1;
    std::vector<int64_t> histogram;
};

struct PgmCursor {
    sqlite3_vtab_cursor base;
    const PgmVtab* vtab = nullptr;
    size_t idx = 0;
    size_t n = 0;
    int64_t upper_bound_key = std::numeric_limits<int64_t>::max();
    bool has_upper_bound = false;
    std::unique_ptr<LookupBatch> batch;
    sqlite3_int64 batch_row = 0;
};

std::mutex g_stats_mutex;
std::unordered_map<std::string, VtabStats> g_vtab_stats;

std::string trim_quotes(const char* raw) {
    if (!raw) return "";
    std::string s(raw);
    while (!s.empty() && (s.front() == ' ' || s.front() == '\t' || s.front() == '\'' || s.front() == '"')) {
        s.erase(s.begin());
    }
    while (!s.empty() && (s.back() == ' ' || s.back() == '\t' || s.back() == '\'' || s.back() == '"')) {
        s.pop_back();
    }
    return s;
}

int pgm_vtab_connect(sqlite3* db, void* /*pAux*/, int argc, const char* const* argv,
                     sqlite3_vtab** ppVtab, char** pzErr) {
    // Expected syntax:
    //   CREATE VIRTUAL TABLE <name> USING pgm_vtab(strategy, epsilon, source[, max_keys[, estimator]]);
    // where:
    //   strategy: 'floor' | 'binary' | 'btree' | 'pgm' | 'sparse' | 'rbs'
    //   epsilon:  PGM epsilon, sparse block stride, or compact RBS prefix bits
    //   source:   'mem:<id>' | 'dense:<count>' | 'osm:<path>' | '<sosd_binary_path>'
    if (argc < 6 || argc > 8) {
        *pzErr = sqlite3_mprintf(
            "expected pgm_vtab(strategy, epsilon, source[, max_keys[, fixed|histogram|pgm|batch]])");
        return SQLITE_ERROR;
    }

    std::string table_name = argv[2] ? argv[2] : "vtab";
    std::string strat_arg  = trim_quotes(argv[3]);
    size_t epsilon         = static_cast<size_t>(std::strtoull(trim_quotes(argv[4]).c_str(), nullptr, 10));
    std::string source_arg = trim_quotes(argv[5]);
    size_t max_keys        = (argc >= 7) ? static_cast<size_t>(std::strtoull(trim_quotes(argv[6]).c_str(), nullptr, 10)) : 0;

    try {
        std::shared_ptr<const Dataset> ds;
        if (source_arg.rfind("mem:", 0) == 0) {
            std::string mem_id = source_arg.substr(4);
            ds = DatasetRegistry::get_dataset(mem_id);
            if (!ds) {
                *pzErr = sqlite3_mprintf("pgm_vtab: registered dataset '%s' not found", mem_id.c_str());
                return SQLITE_ERROR;
            }
        } else if (source_arg.rfind("dense:", 0) == 0) {
            size_t count = static_cast<size_t>(std::strtoull(source_arg.substr(6).c_str(), nullptr, 10));
            ds = Dataset::make_uniform_dense(count, 42);
        } else if (source_arg.rfind("osm:", 0) == 0) {
            ds = Dataset::load_osm_binary(source_arg.substr(4), max_keys);
        } else {
            ds = Dataset::load_sosd_binary(source_arg, max_keys);
        }

        const bool batch = argc == 8 && trim_quotes(argv[7]) == "batch" && !ds->is_osm;
        const char* schema_sql = batch
            ? "CREATE TABLE x(key INTEGER, val INTEGER, probes BLOB HIDDEN)"
            : ds->is_osm
            ? "CREATE TABLE x(node_id INTEGER, lat REAL, lon REAL)"
            : "CREATE TABLE x(key INTEGER, val INTEGER)";

        int rc = sqlite3_declare_vtab(db, schema_sql);
        if (rc != SQLITE_OK) {
            return rc;
        }

        auto vtab = std::make_unique<PgmVtab>();
        std::memset(&vtab->base, 0, sizeof(sqlite3_vtab));
        vtab->table_name = table_name;
        vtab->dataset    = ds;
        vtab->keys_ptr   = ds->keys.data();
        vtab->vals_ptr   = ds->values.data();
        vtab->lats_ptr   = ds->is_osm ? ds->lats.data() : nullptr;
        vtab->lons_ptr   = ds->is_osm ? ds->lons.data() : nullptr;
        vtab->num_rows   = ds->size();
        vtab->is_osm     = ds->is_osm;

        vtab->batch = batch;
        if (argc == 8 && !batch) {
            const std::string estimator = trim_quotes(argv[7]);
            if (estimator == "fixed") {
                vtab->estimator = EstimateMode::Fixed;
            } else if (estimator == "histogram") {
                vtab->estimator = EstimateMode::Histogram;
                vtab->histogram_stride = ds->size() == 0 ? 1 : 1 + (ds->size() - 1) / 64;
                for (size_t i = 0; i < ds->size(); i += vtab->histogram_stride) {
                    vtab->histogram.push_back(ds->keys[i]);
                }
            } else if (estimator == "pgm" && strat_arg == "pgm") {
                vtab->estimator = EstimateMode::Pgm;
            } else {
                throw std::invalid_argument("expected fixed, histogram or pgm (with a PGM strategy)");
            }
            if (sqlite3_libversion_number() < 3038000) {
                throw std::runtime_error("planner experiments require SQLite 3.38 or newer");
            }
        }

        if (strat_arg == "floor") {
            vtab->strategy = std::make_unique<FloorStrategy>(vtab->keys_ptr, vtab->num_rows);
        } else if (strat_arg == "binary") {
            vtab->strategy = std::make_unique<BinarySearchStrategy>(vtab->keys_ptr, vtab->num_rows);
        } else if (strat_arg == "rbs") {
            const std::string arg = trim_quotes(argv[4]);
            size_t bits = 0;
            const auto parsed = std::from_chars(arg.data(), arg.data() + arg.size(), bits);
            if (parsed.ec != std::errc{} || parsed.ptr != arg.data() + arg.size())
                throw std::invalid_argument("expected an RBS prefix width");
            vtab->strategy = std::make_unique<radix::CompactRBS>(
                vtab->keys_ptr, vtab->num_rows, radix::compact_bytes(bits));
        } else if (strat_arg == "sparse") {
            const std::string arg = trim_quotes(argv[4]);
            size_t stride = 0;
            const auto parsed = std::from_chars(arg.data(), arg.data() + arg.size(), stride);
            if (parsed.ec != std::errc{} || parsed.ptr != arg.data() + arg.size() || !stride)
                throw std::invalid_argument("sparse block stride must be a positive integer");
            vtab->strategy = std::make_unique<SparseIndexStrategy>(vtab->keys_ptr, vtab->num_rows, stride);
        } else if (strat_arg == "btree") {
            vtab->strategy = std::make_unique<BTreeStrategy>(vtab->keys_ptr, vtab->num_rows);
        } else if (strat_arg == "pgm") {
            vtab->strategy = create_pgm_strategy(epsilon, vtab->keys_ptr, vtab->num_rows);
        } else {
            *pzErr = sqlite3_mprintf("pgm_vtab: unknown strategy '%s'", strat_arg.c_str());
            return SQLITE_ERROR;
        }

        VtabStats stats;
        stats.table_name       = table_name;
        stats.strategy_name    = vtab->strategy->name();
        stats.num_rows         = vtab->num_rows;
        stats.raw_data_bytes   = ds->raw_data_bytes();
        stats.index_bytes      = vtab->strategy->index_size_bytes();
        stats.segment_count_l0 = vtab->strategy->segment_count_level0();
        stats.total_segments   = vtab->strategy->total_segments();
        stats.segment_sizeof   = vtab->strategy->segment_sizeof();
        stats.tree_height      = vtab->strategy->tree_height();
        stats.build_time_ns    = vtab->strategy->build_time_ns();
#ifdef PGM_PROFILE_SEEKS
        stats.seek_profile = vtab->strategy->seek_profile;
#endif

        {
            std::lock_guard<std::mutex> lock(g_stats_mutex);
            g_vtab_stats[table_name] = stats;
        }

        *ppVtab = &vtab.release()->base;
        return SQLITE_OK;
    } catch (const std::exception& ex) {
        *pzErr = sqlite3_mprintf("pgm_vtab error: %s", ex.what());
        return SQLITE_ERROR;
    }
}

int pgm_vtab_disconnect(sqlite3_vtab* pVtab) {
    auto* vtab = reinterpret_cast<PgmVtab*>(pVtab);
    delete vtab;
    return SQLITE_OK;
}

// Estimate lower_bound(key) using equally spaced rank samples. Interpolate in key
// space between samples, including the last partial bucket. Duplicates may share a rank estimate.
size_t histogram_rank(const PgmVtab& v, int64_t key) {
    if (v.num_rows == 0 || key <= v.keys_ptr[0]) return 0;
    if (key > v.keys_ptr[v.num_rows - 1]) return v.num_rows;
    auto upper = std::lower_bound(v.histogram.begin(), v.histogram.end(), key);
    size_t hi = upper == v.histogram.end() ? v.num_rows - 1
        : static_cast<size_t>(upper - v.histogram.begin()) * v.histogram_stride;
    int64_t hi_key = upper == v.histogram.end() ? v.keys_ptr[hi] : *upper;
    if (hi_key == key) return hi;
    size_t lo = static_cast<size_t>(upper - v.histogram.begin() - 1) * v.histogram_stride;
    int64_t lo_key = *std::prev(upper);
    // Unsigned subtraction preserves the distance across the signed integer boundary.
    uint64_t offset = static_cast<uint64_t>(key) - static_cast<uint64_t>(lo_key);
    uint64_t width = static_cast<uint64_t>(hi_key) - static_cast<uint64_t>(lo_key);
    return lo + static_cast<size_t>(static_cast<long double>(offset) / width * (hi - lo));
}

// Convert each operator to a half-open rank boundary. Parameters and join columns
// can be unavailable at prepare time, in which case the estimate falls back to fixed.
bool bound_rank(const PgmVtab& v, sqlite3_index_info* info, int index, bool after, size_t& rank) {
    if (index < 0) return true;
    sqlite3_value* rhs = nullptr;
    if (sqlite3_vtab_rhs_value(info, index, &rhs) != SQLITE_OK ||
        sqlite3_value_type(rhs) != SQLITE_INTEGER) return false;
    int64_t key = sqlite3_value_int64(rhs);
    if (after && key == std::numeric_limits<int64_t>::max()) {
        rank = v.num_rows;
    } else {
        key += after ? 1 : 0;
        rank = v.estimator == EstimateMode::Pgm ? v.strategy->estimate_rank(key) : histogram_rank(v, key);
    }
    return true;
}

int pgm_vtab_best_index(sqlite3_vtab* pVtab, sqlite3_index_info* pInfo) {
    const auto& v = *reinterpret_cast<const PgmVtab*>(pVtab);
    if (v.batch) {
        for (int i = 0; i < pInfo->nConstraint; ++i) {
            const auto& c = pInfo->aConstraint[i];
            if (c.usable && c.iColumn == 2 && c.op == SQLITE_INDEX_CONSTRAINT_EQ) {
                pInfo->idxNum = kPlanBatch;
                pInfo->aConstraintUsage[i].argvIndex = 1;
                pInfo->aConstraintUsage[i].omit = 1;
                return SQLITE_OK;
            }
        }
        return SQLITE_CONSTRAINT;
    }
    int eq_idx = -1;
    int lower_idx = -1;
    int lower_flag = 0;
    int upper_idx = -1;
    int upper_flag = 0;

    for (int i = 0; i < pInfo->nConstraint; ++i) {
        const auto& c = pInfo->aConstraint[i];
        if (!c.usable || c.iColumn != 0) {
            continue;
        }
        switch (c.op) {
            case SQLITE_INDEX_CONSTRAINT_EQ:
                eq_idx = i;
                break;
            case SQLITE_INDEX_CONSTRAINT_GE:
                if (lower_idx == -1) {
                    lower_idx = i;
                    lower_flag = kPlanGe;
                }
                break;
            case SQLITE_INDEX_CONSTRAINT_GT:
                if (lower_idx == -1) {
                    lower_idx = i;
                    lower_flag = kPlanGt;
                }
                break;
            case SQLITE_INDEX_CONSTRAINT_LE:
                if (upper_idx == -1) {
                    upper_idx = i;
                    upper_flag = kPlanLe;
                }
                break;
            case SQLITE_INDEX_CONSTRAINT_LT:
                if (upper_idx == -1) {
                    upper_idx = i;
                    upper_flag = kPlanLt;
                }
                break;
            default:
                break;
        }
    }

    // Equality takes precedence. Otherwise xFilter receives lower then upper
    // bounds in argv order; idxNum preserves inclusive/exclusive operators.
    // xFilter enforces predicates marked omit=1 instead of asking SQLite to recheck them.
    if (eq_idx != -1) {
        pInfo->idxNum = kPlanEq;
        pInfo->aConstraintUsage[eq_idx].argvIndex = 1;
        pInfo->aConstraintUsage[eq_idx].omit = 1;
        pInfo->estimatedCost = 1.0;
        pInfo->estimatedRows = 1;
    } else {
        int plan = kPlanFullScan;
        int next_argv = 1;
        if (lower_idx != -1) {
            plan |= lower_flag;
            pInfo->aConstraintUsage[lower_idx].argvIndex = next_argv++;
            pInfo->aConstraintUsage[lower_idx].omit = 1;
        }
        if (upper_idx != -1) {
            plan |= upper_flag;
            pInfo->aConstraintUsage[upper_idx].argvIndex = next_argv++;
            pInfo->aConstraintUsage[upper_idx].omit = 1;
        }
        pInfo->idxNum = plan;
        if (plan != kPlanFullScan) {
            pInfo->estimatedCost = 10.0;
            pInfo->estimatedRows = 100;
        } else {
            pInfo->estimatedCost = 1.0e9;
            pInfo->estimatedRows = 100000000;
        }
    }

    if (v.estimator != EstimateMode::Legacy) {
        const bool full_scan = pInfo->idxNum == kPlanFullScan;
        size_t rows = full_scan ? v.num_rows : std::min<size_t>(v.num_rows, eq_idx >= 0 ? 1 : 100);
        if (!full_scan && v.estimator != EstimateMode::Fixed) {
            size_t lo = 0, hi = v.num_rows;
            const bool equality = eq_idx >= 0;
            const bool after_lower = !equality && lower_flag == kPlanGt;
            const bool after_upper = equality || upper_flag == kPlanLe;
            if (bound_rank(v, pInfo, equality ? eq_idx : lower_idx, after_lower, lo) &&
                bound_rank(v, pInfo, equality ? eq_idx : upper_idx, after_upper, hi)) {
                rows = hi > lo ? hi - lo : 0;
            }
        }
        // Charge at least one row of work even for an estimated empty range.
        pInfo->estimatedRows = static_cast<sqlite3_int64>(std::max<size_t>(1, rows));
        pInfo->estimatedCost = (full_scan ? 0.0 : 10.0) + static_cast<double>(pInfo->estimatedRows);
        pInfo->idxStr = sqlite3_mprintf("rows=%lld", pInfo->estimatedRows);
        if (!pInfo->idxStr) return SQLITE_NOMEM;
        pInfo->needToFreeIdxStr = 1;
    }

    // Keys are stored in ascending order on column 0.
    if (pInfo->nOrderBy == 1 && pInfo->aOrderBy[0].iColumn == 0 && !pInfo->aOrderBy[0].desc) {
        pInfo->orderByConsumed = 1;
    }

    return SQLITE_OK;
}

int pgm_vtab_open(sqlite3_vtab* pVtab, sqlite3_vtab_cursor** ppCursor) {
    auto* cur = new PgmCursor();
    std::memset(&cur->base, 0, sizeof(sqlite3_vtab_cursor));
    cur->vtab = reinterpret_cast<const PgmVtab*>(pVtab);
    cur->n = cur->vtab->num_rows;
    *ppCursor = &cur->base;
    return SQLITE_OK;
}

int pgm_vtab_close(sqlite3_vtab_cursor* pCursor) {
    auto* cur = reinterpret_cast<PgmCursor*>(pCursor);
    delete cur;
    return SQLITE_OK;
}

// Normalize a comparison against an INTEGER column to an inclusive bound.
// xBestIndex sets omit=1, so SQLite will not recheck coerced values for us.
// Return false if no integer can satisfy the predicate.
bool integer_bound(sqlite3_value* rhs, int op, int64_t& bound) {
    constexpr auto low = std::numeric_limits<int64_t>::min();
    constexpr auto high = std::numeric_limits<int64_t>::max();
    const bool lower = op == kPlanGt || op == kPlanGe;
    const bool upper = op == kPlanLt || op == kPlanLe;
    const int type = sqlite3_value_numeric_type(rhs);
    if (type == SQLITE_NULL) return false;
    if (type == SQLITE_TEXT || type == SQLITE_BLOB) {
        // Non-numeric TEXT and BLOB sort after every integer.
        bound = high;
        return upper;
    }
    if (type == SQLITE_FLOAT) {
        const double x = sqlite3_value_double(rhs);
        // INT64_MAX rounds to 2^63 as a double. Check before conversion.
        if (x >= 0x1p63) { bound = high; return upper; }
        if (x < -0x1p63) { bound = low; return lower; }
        if (std::trunc(x) != x) {
            if (op == kPlanEq) return false;
            bound = static_cast<int64_t>(lower ? std::ceil(x) : std::floor(x));
            return true;
        }
        bound = static_cast<int64_t>(x);
    } else {
        bound = sqlite3_value_int64(rhs);
    }
    if (op == kPlanGt) {
        if (bound == high) return false;
        ++bound;
    } else if (op == kPlanLt) {
        if (bound == low) return false;
        --bound;
    }
    return true;
}

int pgm_vtab_filter(sqlite3_vtab_cursor* pCursor, int idxNum, const char* /*idxStr*/,
                    int argc, sqlite3_value** argv) {
    auto* cur = reinterpret_cast<PgmCursor*>(pCursor);
    const PgmVtab* vtab = cur->vtab;
    cur->n = vtab->num_rows;
    cur->idx = cur->n;
    cur->has_upper_bound = false;
    if (idxNum == kPlanBatch) {
        if (argc != 1 || sqlite3_value_type(argv[0]) != SQLITE_BLOB) return SQLITE_MISMATCH;
        try {
            cur->batch = std::make_unique<LookupBatch>();
            cur->batch_row = 0;
            cur->batch->assign(sqlite3_value_blob(argv[0]), sqlite3_value_bytes(argv[0]));
            cur->batch->pop(*vtab->dataset, *vtab->strategy, cur->idx);
            return SQLITE_OK;
        } catch (const std::bad_alloc&) {
            return SQLITE_NOMEM;
        } catch (const std::exception&) {
            return SQLITE_MISMATCH;
        }
    }

    // Every strategy returns a candidate row rank; the cursor then walks the
    // original sorted arrays, keeping xColumn/xNext identical across setups.
    if (idxNum == kPlanEq && argc >= 1) {
        int64_t target;
        if (!integer_bound(argv[0], kPlanEq, target)) return SQLITE_OK;
        cur->idx = vtab->strategy->seek_lower_bound(target);
        cur->upper_bound_key = target;
        cur->has_upper_bound = true;
        return SQLITE_OK;
    }

    int arg_pos = 0;
    const int lower = idxNum & (kPlanGe | kPlanGt);
    const int upper = idxNum & (kPlanLe | kPlanLt);
    int64_t lo = 0;
    if (lower && (arg_pos >= argc || !integer_bound(argv[arg_pos++], lower, lo))) return SQLITE_OK;
    if (upper) {
        if (arg_pos >= argc || !integer_bound(argv[arg_pos], upper, cur->upper_bound_key)) return SQLITE_OK;
        cur->has_upper_bound = true;
    }
    cur->idx = lower ? vtab->strategy->seek_lower_bound(lo) : 0;
    return SQLITE_OK;
}

int pgm_vtab_next(sqlite3_vtab_cursor* pCursor) {
    auto* cur = reinterpret_cast<PgmCursor*>(pCursor);
    if (cur->batch) {
        ++cur->batch_row;
        if (!cur->batch->pop(*cur->vtab->dataset, *cur->vtab->strategy, cur->idx)) cur->idx = cur->n;
        return SQLITE_OK;
    }
    ++cur->idx;
    return SQLITE_OK;
}

int pgm_vtab_eof(sqlite3_vtab_cursor* pCursor) {
    auto* cur = reinterpret_cast<PgmCursor*>(pCursor);
    if (cur->idx >= cur->n) {
        return 1;
    }
    if (cur->has_upper_bound && cur->vtab->keys_ptr[cur->idx] > cur->upper_bound_key) {
        return 1;
    }
    return 0;
}

int pgm_vtab_column(sqlite3_vtab_cursor* pCursor, sqlite3_context* ctx, int iCol) {
    auto* cur = reinterpret_cast<const PgmCursor*>(pCursor);
    const PgmVtab* vtab = cur->vtab;
    size_t i = cur->idx;

    if (iCol == 0) {
        sqlite3_result_int64(ctx, static_cast<sqlite3_int64>(vtab->keys_ptr[i]));
    } else if (!vtab->is_osm && iCol == 1) {
        sqlite3_result_int64(ctx, static_cast<sqlite3_int64>(vtab->vals_ptr[i]));
    } else if (cur->batch && iCol == 2) {
        const auto& keys = cur->batch->keys;
        sqlite3_result_blob64(ctx, keys.data(), keys.size() * sizeof(int64_t), SQLITE_TRANSIENT);
    } else if (vtab->is_osm && iCol == 1) {
        sqlite3_result_double(ctx, vtab->lats_ptr[i]);
    } else if (vtab->is_osm && iCol == 2) {
        sqlite3_result_double(ctx, vtab->lons_ptr[i]);
    } else {
        sqlite3_result_null(ctx);
    }
    return SQLITE_OK;
}

int pgm_vtab_rowid(sqlite3_vtab_cursor* pCursor, sqlite_int64* pRowid) {
    auto* cur = reinterpret_cast<const PgmCursor*>(pCursor);
    *pRowid = cur->batch ? cur->batch_row : static_cast<sqlite_int64>(cur->idx);
    return SQLITE_OK;
}

// Note: xUpdate is intentionally nullptr to enforce READ-ONLY semantics at the SQLite engine level.
sqlite3_module kPgmVtabModule = {
    0,                   // iVersion
    pgm_vtab_connect,    // xCreate
    pgm_vtab_connect,    // xConnect
    pgm_vtab_best_index, // xBestIndex
    pgm_vtab_disconnect, // xDisconnect
    pgm_vtab_disconnect, // xDestroy
    pgm_vtab_open,       // xOpen
    pgm_vtab_close,      // xClose
    pgm_vtab_filter,     // xFilter
    pgm_vtab_next,       // xNext
    pgm_vtab_eof,        // xEof
    pgm_vtab_column,     // xColumn
    pgm_vtab_rowid,      // xRowid
    nullptr,             // xUpdate (MUST BE NULL: strictly read-only virtual table)
    nullptr,             // xBegin
    nullptr,             // xSync
    nullptr,             // xCommit
    nullptr,             // xRollback
    nullptr,             // xFindFunction
    nullptr,             // xRename
    nullptr,             // xSavepoint
    nullptr,             // xRelease
    nullptr,             // xRollbackTo
    nullptr,             // xShadowName
    nullptr              // xIntegrity
};

void sql_fn_pgm_vtab_index_bytes(sqlite3_context* ctx, int argc, sqlite3_value** argv) {
    if (argc < 1) {
        sqlite3_result_null(ctx);
        return;
    }
    const char* name = reinterpret_cast<const char*>(sqlite3_value_text(argv[0]));
    VtabStats st;
    if (name && get_vtab_stats(name, &st)) {
        sqlite3_result_int64(ctx, static_cast<sqlite3_int64>(st.index_bytes));
    } else {
        sqlite3_result_null(ctx);
    }
}

} // namespace

int register_pgm_vtab(sqlite3* db) {
    int rc = sqlite3_create_module(db, "pgm_vtab", &kPgmVtabModule, nullptr);
    if (rc != SQLITE_OK) return rc;
    rc = sqlite3_create_function(db, "pgm_vtab_index_bytes", 1, SQLITE_UTF8, nullptr,
                                 sql_fn_pgm_vtab_index_bytes, nullptr, nullptr);
    return rc;
}

bool get_vtab_stats(const std::string& table_name, VtabStats* out) {
    std::lock_guard<std::mutex> lock(g_stats_mutex);
    auto it = g_vtab_stats.find(table_name);
    if (it == g_vtab_stats.end()) {
        return false;
    }
    if (out) {
        *out = it->second;
    }
    return true;
}

#ifdef PGM_VTAB_LOADABLE_EXT
extern "C" {
#ifdef _WIN32
__declspec(dllexport)
#endif
int sqlite3_pgmvtab_init(sqlite3* db, char** /*pzErrMsg*/, const sqlite3_api_routines* pApi) {
    SQLITE_EXTENSION_INIT2(pApi);
    return register_pgm_vtab(db);
}
}
#endif
