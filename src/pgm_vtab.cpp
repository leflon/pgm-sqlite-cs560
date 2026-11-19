#include "pgm_vtab.hpp"

#ifdef PGM_VTAB_LOADABLE_EXT
#include "sqlite3ext.h"
SQLITE_EXTENSION_INIT1
#endif

#include <algorithm>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <memory>
#include <mutex>
#include <string>
#include <unordered_map>

namespace {

// Index constraint bitmask encoded in sqlite3_index_info::idxNum
constexpr int kPlanFullScan = 0;
constexpr int kPlanEq       = 1 << 0;
constexpr int kPlanGe       = 1 << 1;
constexpr int kPlanGt       = 1 << 2;
constexpr int kPlanLe       = 1 << 3;
constexpr int kPlanLt       = 1 << 4;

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
};

struct PgmCursor {
    sqlite3_vtab_cursor base;
    const PgmVtab* vtab = nullptr;
    size_t idx = 0;
    size_t n = 0;
    int64_t upper_bound_key = std::numeric_limits<int64_t>::max();
    bool has_upper_bound = false;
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
    //   CREATE VIRTUAL TABLE <name> USING pgm_vtab(strategy, epsilon, source[, max_keys]);
    // where:
    //   strategy: 'floor' | 'binary' | 'btree' | 'pgm'
    //   epsilon:  integer (used when strategy == 'pgm', e.g. 16, 64, 256, 1024; ignored otherwise)
    //   source:   'mem:<id>' | 'dense:<count>' | 'osm:<path>' | '<sosd_binary_path>'
    if (argc < 6) {
        *pzErr = sqlite3_mprintf(
            "pgm_vtab requires at least 3 module arguments: (strategy, epsilon, source[, max_keys])");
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

        const char* schema_sql = ds->is_osm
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

        if (strat_arg == "floor") {
            vtab->strategy = std::make_unique<FloorStrategy>(vtab->keys_ptr, vtab->num_rows);
        } else if (strat_arg == "binary") {
            vtab->strategy = std::make_unique<BinarySearchStrategy>(vtab->keys_ptr, vtab->num_rows);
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

int pgm_vtab_best_index(sqlite3_vtab* /*pVtab*/, sqlite3_index_info* pInfo) {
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

    // Keys are stored strictly sorted ascending on column 0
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

int pgm_vtab_filter(sqlite3_vtab_cursor* pCursor, int idxNum, const char* /*idxStr*/,
                    int argc, sqlite3_value** argv) {
    auto* cur = reinterpret_cast<PgmCursor*>(pCursor);
    const PgmVtab* vtab = cur->vtab;
    cur->n = vtab->num_rows;

    // Every strategy returns a candidate row rank; the cursor then walks the
    // original sorted arrays, keeping xColumn/xNext identical across setups.
    if (idxNum == kPlanEq && argc >= 1) {
        int64_t target = sqlite3_value_int64(argv[0]);
        cur->idx = vtab->strategy->find_first_ge(target);
        cur->upper_bound_key = target;
        cur->has_upper_bound = true;
        return SQLITE_OK;
    }

    int arg_pos = 0;
    if ((idxNum & (kPlanGe | kPlanGt)) && arg_pos < argc) {
        int64_t lo = sqlite3_value_int64(argv[arg_pos++]);
        if (idxNum & kPlanGt) {
            // Convert strict comparisons to inclusive bounds without overflowing.
            if (lo == std::numeric_limits<int64_t>::max()) {
                cur->idx = cur->n;
                cur->has_upper_bound = false;
                return SQLITE_OK;
            }
            lo += 1;
        }
        cur->idx = vtab->strategy->find_first_ge(lo);
    } else {
        cur->idx = 0;
    }

    if ((idxNum & (kPlanLe | kPlanLt)) && arg_pos < argc) {
        int64_t hi = sqlite3_value_int64(argv[arg_pos++]);
        if (idxNum & kPlanLt) {
            if (hi == std::numeric_limits<int64_t>::min()) {
                cur->idx = cur->n;
                cur->has_upper_bound = false;
                return SQLITE_OK;
            }
            hi -= 1;
        }
        cur->upper_bound_key = hi;
        cur->has_upper_bound = true;
    } else {
        cur->has_upper_bound = false;
    }

    return SQLITE_OK;
}

int pgm_vtab_next(sqlite3_vtab_cursor* pCursor) {
    auto* cur = reinterpret_cast<PgmCursor*>(pCursor);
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
    *pRowid = static_cast<sqlite_int64>(cur->idx);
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
