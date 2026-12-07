#include "bench_support.hpp"
#include "way_trace.hpp"

#include <array>
#include <chrono>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <tuple>

namespace {
using Clock = std::chrono::steady_clock;
namespace fs = std::filesystem;

uint64_t ns_since(Clock::time_point start) {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - start).count();
}

class Statement {
public:
    Statement(sqlite3* db, const std::string& sql) : db_(db) {
        check_sql(sqlite3_prepare_v2(db, sql.c_str(), -1, &stmt_, nullptr), db, sql);
    }
    ~Statement() { sqlite3_finalize(stmt_); }
    Statement(const Statement&) = delete;
    Statement& operator=(const Statement&) = delete;
    bool row() {
        int rc = sqlite3_step(stmt_);
        if (rc == SQLITE_ROW) return true;
        if (rc != SQLITE_DONE) check_sql(rc, db_, "step");
        return false;
    }
    void bind(int at, int64_t value) { check_sql(sqlite3_bind_int64(stmt_, at, value), db_, "bind"); }
    void reset() { check_sql(sqlite3_reset(stmt_), db_, "reset"); }
    int64_t integer(int col) const { return sqlite3_column_int64(stmt_, col); }
    double real(int col) const { return sqlite3_column_double(stmt_, col); }
    std::string text(int col) const {
        return reinterpret_cast<const char*>(sqlite3_column_text(stmt_, col));
    }
private:
    sqlite3* db_;
    sqlite3_stmt* stmt_ = nullptr;
};

struct Options {
    std::string mode, source = "skew";
    fs::path output = "results/study";
    size_t n = 100'000, repeats = 5, seed = 560;
    fs::path ways;
    std::string trace_order = "way";
    size_t calibration_queries = 20'000, queries = 100'000, budget_bytes = 65'536, sparse_stride = 256;
    std::vector<std::pair<size_t, size_t>> sessions;
};

size_t number(const std::string& value) {
    if (value.empty() || value.find_first_not_of("0123456789") != std::string::npos)
        throw std::invalid_argument("expected a nonnegative integer: " + value);
    return std::stoull(value);
}

Options options(int argc, char** argv) {
    if (argc < 2 || (std::string(argv[1]) != "cost" && std::string(argv[1]) != "planner" &&
                     std::string(argv[1]) != "trace"))
        throw std::invalid_argument("pgm_index_study cost|planner|trace [--source skew|dense|SOSD_PATH|osm:PATH] "
            "[--n N] [--session POINTS,RANGES] [--sparse-stride N] [--repeats N] [--seed N] [--output-dir PATH]; "
            "trace: --source osm:PATH --ways TSV [--calibration-queries K] [--queries Q] "
            "[--budget-bytes B] [--order way|shuffled]");
    Options o;
    o.mode = argv[1];
    if (o.mode == "trace") o.n = 0;
    for (int i = 2; i < argc; i += 2) {
        std::string key = argv[i];
        if (i + 1 == argc) throw std::invalid_argument("missing value for " + key);
        std::string value = argv[i + 1];
        if (key == "--source") o.source = value;
        else if (key == "--output-dir") o.output = value;
        else if (key == "--n") o.n = number(value);
        else if (key == "--session" && o.mode == "cost") {
            auto comma = value.find(',');
            if (comma == std::string::npos) throw std::invalid_argument("expected --session POINTS,RANGES");
            o.sessions.emplace_back(number(value.substr(0, comma)), number(value.substr(comma + 1)));
        }
        else if (key == "--repeats") o.repeats = number(value);
        else if (key == "--seed") o.seed = number(value);
        else if (key == "--sparse-stride" && o.mode == "cost") o.sparse_stride = number(value);
        else if (key == "--ways" && o.mode == "trace") o.ways = value;
        else if (key == "--calibration-queries" && o.mode == "trace") o.calibration_queries = number(value);
        else if (key == "--queries" && o.mode == "trace") o.queries = number(value);
        else if (key == "--budget-bytes" && o.mode == "trace") o.budget_bytes = number(value);
        else if (key == "--order" && o.mode == "trace") o.trace_order = value;
        else throw std::invalid_argument("unknown option: " + key);
    }
    if (!o.repeats) throw std::invalid_argument("--repeats must be positive");
    if (o.mode == "trace" && (o.source.compare(0, 4, "osm:") != 0 || o.ways.empty() ||
                              !o.queries || !o.calibration_queries ||
                              (o.trace_order != "way" && o.trace_order != "shuffled")))
        throw std::invalid_argument("trace needs an OSM source, --ways, positive lookup counts and --order way|shuffled");
    if (o.sessions.empty()) o.sessions.emplace_back(20'000, 200);
    return o;
}

std::shared_ptr<Dataset> dataset(const Options& o) {
    if (o.source == "dense") return Dataset::make_uniform_dense(o.n);
    if (o.source.compare(0, 4, "osm:") == 0) return Dataset::load_osm_binary(o.source.substr(4), o.n);
    if (o.source != "skew") return Dataset::load_sosd_binary(o.source, o.n, true);
    auto ds = Dataset::make_uniform_dense(o.n);
    ds->name = "skew_" + std::to_string(o.n);
    // Alternating dense and sparse stretches with duplicate keys, independent of the query seed.
    std::mt19937_64 rng(42);
    int64_t key = 42;
    for (size_t i = 0; i < ds->size(); ++i) {
        if (i % 11 != 0) key += 1 + rng() % (i / 193 % 2 ? 4096 : 4);
        ds->keys[i] = key;
    }
    return ds;
}

std::string csv_field(const std::string& value) {
    std::string out = "\"";
    for (char c : value) {
        if (c == '"') out += '"';
        out += c;
    }
    return out + '"';
}

struct Candidate {
    std::string strategy;
    size_t parameter;
};

void create_subject(sqlite3* db, const Candidate& candidate, const std::string& estimator = "") {
    exec_sql(db, "CREATE VIRTUAL TABLE subject USING pgm_vtab(" + candidate.strategy + "," +
                 std::to_string(candidate.parameter) + ",mem:study,0" + (estimator.empty() ? "" : "," + estimator) + ")");
}

uint64_t execute_reads(Statement& point, Statement& range, const std::vector<Query>& queries) {
    uint64_t checksum = 0;
    for (const Query& q : queries) {
        const bool is_point = q.width == 1;
        Statement& stmt = is_point ? point : range;
        stmt.reset();
        stmt.bind(1, q.a);
        if (!is_point) stmt.bind(2, q.b);
        while (stmt.row()) {
            uint64_t value = static_cast<uint64_t>(stmt.integer(0));
            if (!is_point) value ^= static_cast<uint64_t>(stmt.integer(1));
            checksum += value + 1;
        }
    }
    return checksum;
}

void cost_study(const Options& o, const Dataset& ds, std::ostream& out) {
    out << "dataset,n,phase,repeat,seed,setup_name,index_bytes,build_time_ns,setup_ns,point_queries,"
           "range_queries,point_total_ns,range_total_ns,total_ns,checksum\n";
    const std::string key = ds.is_osm ? "node_id" : "key";
    const std::string value = ds.is_osm ? "rowid" : "val";
    const std::string point_sql = "SELECT " + value + " FROM subject WHERE " + key + "=?1";
    const std::string range_sql = "SELECT " + key + "," + value + " FROM subject WHERE " + key +
                                  " BETWEEN ?1 AND ?2 ORDER BY " + key;
    std::mt19937_64 order(o.seed);
    std::vector<Candidate> candidates{{"binary", 0}, {"pgm", 16}, {"pgm", 64}, {"pgm", 256}, {"pgm", 1024}};
    if (o.sparse_stride) candidates.push_back({"sparse", o.sparse_stride});
    auto sessions = o.sessions;
    sessions.insert(sessions.begin(), {20'000, 256});
    for (size_t batch = 0; batch < sessions.size(); ++batch) {
        bool calibration = batch == 0;
        auto [point_count, range_count] = sessions[batch];
        for (size_t rep = 0; rep < o.repeats; ++rep) {
            const uint64_t seed = o.seed + 4 * rep + (calibration ? 0 : 2);
            auto points = make_point_workload(ds, point_count, seed);
            auto ranges = make_range_workload(ds, range_count, seed + 1);
            std::vector<Query> mixed;
            if (!calibration) {
                mixed = points;
                mixed.insert(mixed.end(), ranges.begin(), ranges.end());
                std::mt19937_64 shuffle(seed);
                std::shuffle(mixed.begin(), mixed.end(), shuffle);
            }
            std::shuffle(candidates.begin(), candidates.end(), order);
            uint64_t expected_checksum = 0;
            for (const auto& candidate : candidates) {
                Db db;
                auto start = Clock::now();
                create_subject(db.get(), candidate);
                Statement point(db.get(), point_sql), range(db.get(), range_sql);
                auto ready = Clock::now();
                uint64_t setup_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(ready - start).count();
                uint64_t point_ns = 0, range_ns = 0, checksum;
                if (calibration) {
                    checksum = execute_reads(point, range, points);
                    point_ns = ns_since(ready);
                    auto range_start = Clock::now();
                    checksum += execute_reads(point, range, ranges);
                    range_ns = ns_since(range_start);
                } else {
                    checksum = execute_reads(point, range, mixed);
                }
                uint64_t total_ns = ns_since(start);
                if (&candidate == &candidates.front()) expected_checksum = checksum;
                if (checksum != expected_checksum) throw std::runtime_error("session result checksum mismatch");
                VtabStats stats;
                if (!get_vtab_stats("subject", &stats)) throw std::runtime_error("missing strategy statistics");
                out << csv_field(ds.name) << ',' << ds.size() << ',' << (calibration ? "calibration" : "heldout")
                    << ',' << rep << ',' << seed << ',' << stats.strategy_name << ',' << stats.index_bytes
                    << ',' << stats.build_time_ns << ',' << setup_ns << ',' << points.size() << ',' << ranges.size()
                    << ',' << (calibration ? std::to_string(point_ns) : "") << ','
                    << (calibration ? std::to_string(range_ns) : "") << ',' << total_ns << ',' << checksum << '\n';
            }
        }
    }
}

std::string explain(sqlite3* db, const std::string& sql) {
    Statement stmt(db, "EXPLAIN QUERY PLAN " + sql);
    std::string plan;
    while (stmt.row()) {
        if (!plan.empty()) plan += " | ";
        plan += stmt.text(3);
    }
    return plan;
}

struct TraceTiming {
    std::string name;
    size_t bytes = 0;
    uint64_t setup_ns = 0, read_ns = 0;
    uint64_t total() const { return setup_ns + read_ns; }
};

TraceTiming time_trace(const Candidate& candidate, const WaySample& sample, size_t budget) {
    const auto start = Clock::now();
    Db db;
    create_subject(db.get(), candidate);
    VtabStats stats;
    if (!get_vtab_stats("subject", &stats)) throw std::runtime_error("missing trace index statistics");
    Statement point(db.get(), "SELECT lat,lon FROM subject WHERE node_id=?1");
    const auto ready = Clock::now();
    TraceTiming timing{stats.strategy_name, stats.index_bytes,
                       static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::nanoseconds>(ready - start).count())};
    if (timing.bytes <= budget) {
        for (const auto& ref : sample.references) {
            point.reset();
            point.bind(1, ref.key);
            if (!point.row() || point.real(0) != ref.latitude || point.real(1) != ref.longitude || point.row())
                throw std::runtime_error("incorrect coordinate lookup for node " + std::to_string(ref.key));
        }
        timing.read_ns = ns_since(ready);
    }
    return timing;
}

struct TraceProfile {
    Candidate candidate;
    TraceTiming training;
    double prediction = 0;
};

void trace_study(const Options& o, const Dataset& ds, std::ostream& out) {
    const auto split = load_way_split(o.ways, ds, o.calibration_queries, o.queries, o.seed,
                                      o.trace_order == "shuffled");
    std::vector<Candidate> candidates{{"binary", 0}};
    const size_t entries = o.budget_bytes / sizeof(int64_t);
    if (entries) {
        const size_t stride = ds.size() / entries + (ds.size() % entries != 0);
        candidates.push_back({"sparse", stride});
        candidates.push_back({"pgm", 64});
    }
    out << "dataset,n,seed,order,budget_bytes,repeat,calibration_queries,heldout_queries,"
           "calibration_ways,heldout_ways,calibration_first_way,calibration_last_way,heldout_first_way,heldout_last_way,"
           "setup_name,index_bytes,eligible,selected,calibration_wall_ns,train_setup_ns,train_read_ns,predicted_ns,"
           "heldout_setup_ns,heldout_read_ns,heldout_total_ns,policy_total_ns\n";
    out << std::setprecision(17);
    std::mt19937_64 order(o.seed);
    for (size_t rep = 0; rep < o.repeats; ++rep) {
        std::vector<TraceProfile> profiles;
        const auto start = Clock::now();
        std::shuffle(candidates.begin(), candidates.end(), order);
        for (const auto& candidate : candidates) {
            TraceProfile profile{candidate, {"binary"}};
            if (candidates.size() > 1) {
                profile.training = time_trace(candidate, split.calibration, o.budget_bytes);
                profile.prediction = profile.training.bytes <= o.budget_bytes
                    ? profile.training.setup_ns + static_cast<double>(profile.training.read_ns) *
                                                  o.queries / o.calibration_queries
                    : std::numeric_limits<double>::infinity();
            }
            profiles.push_back(std::move(profile));
        }
        const auto best = std::min_element(profiles.begin(), profiles.end(), [](const auto& a, const auto& b) {
            return std::tie(a.prediction, a.training.bytes, a.training.name) <
                   std::tie(b.prediction, b.training.bytes, b.training.name);
        });
        const std::string chosen = best->training.name;
        const uint64_t fit_ns = candidates.size() > 1 ? ns_since(start) : 0;

        // Freeze the choice before opening any held-out connection. A selected
        // binary session and the fixed-binary control share the same observation.
        std::shuffle(profiles.begin(), profiles.end(), order);
        uint64_t policy_ns = 0, binary_ns = 0;
        for (const auto& profile : profiles) {
            const auto& train = profile.training;
            const bool eligible = train.bytes <= o.budget_bytes;
            const bool selected = train.name == chosen;
            out << csv_field(ds.name) << ',' << ds.size() << ',' << o.seed << ',' << o.trace_order << ','
                << o.budget_bytes << ',' << rep << ',' << o.calibration_queries << ',' << o.queries << ','
                << split.calibration.way_ids.size() << ',' << split.evaluation.way_ids.size() << ','
                << split.calibration.way_ids.front() << ',' << split.calibration.way_ids.back() << ','
                << split.evaluation.way_ids.front() << ',' << split.evaluation.way_ids.back() << ','
                << train.name << ',' << train.bytes << ',' << eligible << ',' << selected << ',' << fit_ns << ','
                << train.setup_ns << ',' << train.read_ns << ',';
            if (eligible && candidates.size() > 1) out << profile.prediction;
            out << ',';
            if (eligible) {
                const auto heldout = time_trace(profile.candidate, split.evaluation, o.budget_bytes);
                if (heldout.bytes != train.bytes) throw std::runtime_error("index footprint changed on same snapshot");
                out << heldout.setup_ns << ',' << heldout.read_ns << ',' << heldout.total() << ',';
                if (selected) {
                    policy_ns = fit_ns + heldout.total();
                    out << policy_ns;
                }
                if (profile.candidate.strategy == "binary") binary_ns = heldout.total();
            } else {
                out << ",,,";
            }
            out << '\n';
        }
        std::cout << "repeat=" << rep << " selected=" << chosen << " calibration_ms=" << fit_ns / 1e6
                  << " policy_ms=" << policy_ns / 1e6 << " fixed_binary_ms=" << binary_ns / 1e6 << '\n';
    }
}

size_t estimated_rows(const std::string& range_plan) {
    const size_t pos = range_plan.find(":rows=");
    if (pos == std::string::npos) throw std::runtime_error("missing estimatedRows in " + range_plan);
    return std::stoull(range_plan.substr(pos + 6));
}

struct JoinCase {
    std::string name;
    size_t window;
    int64_t lo, hi;
    size_t range_rows, join_rows;
};

std::vector<JoinCase> join_cases(const Dataset& ds, const std::vector<int64_t>& probe_keys) {
    const std::array<std::pair<const char*, size_t>, 3> widths{{
        {"narrow", std::max<size_t>(1, ds.size() / 100'000)},
        {"medium", std::max<size_t>(1, ds.size() / 100)}, {"wide", ds.size() / 2}}};
    std::vector<JoinCase> cases;
    for (const auto& [name, width] : widths) {
        for (size_t percent : {5, 25, 45}) {
            size_t first = ds.size() * percent / 100;
            int64_t lo = ds.keys[first], hi = ds.keys[std::min(ds.size() - 1, first + width)];
            auto begin = std::lower_bound(ds.keys.begin(), ds.keys.end(), lo);
            auto end = std::lower_bound(begin, ds.keys.end(), hi);
            size_t matches = 0;
            for (auto p = std::lower_bound(probe_keys.begin(), probe_keys.end(), lo);
                 p != probe_keys.end() && *p < hi; ++p) {
                auto equal = std::equal_range(begin, end, *p);
                matches += static_cast<size_t>(equal.second - equal.first);
            }
            cases.push_back({name, percent, lo, hi, static_cast<size_t>(end - begin), matches});
        }
    }
    return cases;
}

void planner_study(const Options& o, const Dataset& ds, std::ostream& out) {
    out << "dataset,n,estimator,repeat,seed,case_name,window_pct,lo,hi,range_estimate,range_actual,join_rows,"
           "prepare_ns,execute_ns,total_ns,join_plan\n";
    const std::string key = ds.is_osm ? "node_id" : "key";
    const size_t n = ds.size();
    std::vector<int64_t> probe_keys;
    const size_t stride = std::max<size_t>(1, n / 2048);
    for (size_t i = 0; i < n; i += stride)
        if (probe_keys.empty() || probe_keys.back() != ds.keys[i]) probe_keys.push_back(ds.keys[i]);
    auto cases = join_cases(ds, probe_keys);
    std::array<std::string, 3> modes{"fixed", "histogram", "pgm"};
    std::mt19937_64 order(o.seed);
    for (size_t rep = 0; rep < o.repeats; ++rep) {
        std::shuffle(modes.begin(), modes.end(), order);
        std::shuffle(cases.begin(), cases.end(), order);
        for (const auto& mode : modes) {
            Db db;
            create_subject(db.get(), {"pgm", 64}, mode);
            exec_sql(db.get(), "CREATE TABLE probes(k INTEGER PRIMARY KEY)");
            exec_sql(db.get(), "BEGIN");
            Statement insert(db.get(), "INSERT INTO probes VALUES(?)");
            for (auto k : probe_keys) {
                insert.reset();
                insert.bind(1, k);
                insert.row();
            }
            exec_sql(db.get(), "COMMIT");
            exec_sql(db.get(), "ANALYZE probes");
            // All estimators execute the same PGM strategy, join and literal ranges.
            for (const auto& item : cases) {
                std::string predicate = " WHERE s." + key + ">=" + std::to_string(item.lo) +
                                        " AND s." + key + "<" + std::to_string(item.hi);
                std::string sql = "SELECT count(*) FROM subject s JOIN probes p ON s." + key + "=p.k" + predicate;
                auto start = Clock::now();
                Statement stmt(db.get(), sql);
                auto ready = Clock::now();
                if (!stmt.row()) throw std::runtime_error("join returned no aggregate");
                size_t actual_join = static_cast<size_t>(stmt.integer(0));
                if (stmt.row()) throw std::runtime_error("unexpected second aggregate");
                auto finished = Clock::now();
                if (actual_join != item.join_rows) throw std::runtime_error("join result mismatch");
                auto prepare_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(ready - start).count();
                auto exec_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(finished - ready).count();
                auto estimate = estimated_rows(explain(db.get(), "SELECT * FROM subject s" + predicate));
                out << csv_field(ds.name) << ',' << n << ',' << mode << ',' << rep << ',' << o.seed << ',' << item.name
                    << ',' << item.window << ',' << item.lo << ',' << item.hi << ',' << estimate << ','
                    << item.range_rows << ',' << actual_join << ','
                    << prepare_ns << ',' << exec_ns << ',' << (prepare_ns + exec_ns) << ',' << csv_field(explain(db.get(), sql)) << '\n';
            }
        }
    }
}
} // namespace

int main(int argc, char** argv) {
    try {
        Options o = options(argc, argv);
        auto ds = dataset(o);
        if (!ds->size()) throw std::invalid_argument("study requires a nonempty dataset");
        DatasetRegistry::register_dataset("study", ds);
        fs::create_directories(o.output);
        fs::path file = o.output / (o.mode == "cost" ? "cost_sessions.csv" : o.mode + ".csv");
        uint64_t nonce;
        sqlite3_randomness(sizeof(nonce), &nonce);
        fs::path temporary = file;
        temporary += "." + std::to_string(nonce) + ".tmp";
        try {
            std::ofstream out;
            out.exceptions(std::ios::failbit | std::ios::badbit);
            out.open(temporary);
            if (o.mode == "cost") cost_study(o, *ds, out);
            else if (o.mode == "trace") trace_study(o, *ds, out);
            else planner_study(o, *ds, out);
            out.close();
            fs::rename(temporary, file);
        } catch (...) {
            std::error_code ignored;
            fs::remove(temporary, ignored);
            throw;
        }
        std::cout << "SQLite " << sqlite3_libversion() << ", " << ds->name << ", n=" << ds->size()
                  << ", seed=" << o.seed << ", repeats=" << o.repeats << "\n" << file << '\n';
        return 0;
    } catch (const std::exception& ex) {
        std::cerr << "ERROR: " << ex.what() << '\n';
        return 1;
    }
}
