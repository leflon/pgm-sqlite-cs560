#include "bench_support.hpp"
#include "study.hpp"

#include <array>
#include <chrono>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <tuple>

namespace {
using namespace study;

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
    const std::string key = ds.is_osm ? "node_id" : "key";
    const std::string value = ds.is_osm ? "rowid" : "val";
    const std::string point_sql = "SELECT " + value + " FROM subject WHERE " + key + "=?1";
    const std::string range_sql = "SELECT " + key + "," + value + " FROM subject WHERE " + key +
                                  " BETWEEN ?1 AND ?2 ORDER BY " + key;
    run_cost(o, ds, out, [&](const Candidate& candidate, const CostQueries& queries) {
        Db db;
        CostTiming t;
        const bool native = candidate.strategy == "native_index";
        if (native) {
            exec_sql(db.get(), "CREATE VIRTUAL TABLE input_rows USING pgm_vtab(binary,0,mem:study,0)");
            // Preserve the source row rank returned by the OSM point workload.
            const std::string columns = ds.is_osm ? "rowid AS rowid,node_id,lat,lon" : "key,val";
            exec_sql(db.get(), "CREATE TABLE subject AS SELECT " + columns + " FROM input_rows ORDER BY " + key);
        }
        const auto start = Clock::now();
        if (native) {
            exec_sql(db.get(), "CREATE INDEX subject_key ON subject(" + key + ")");
            t.build_ns = ns_since(start);
            t.name = candidate.strategy;
        } else {
            create_subject(db.get(), candidate);
        }
        Statement point(db.get(), point_sql), range(db.get(), range_sql);
        time_reads(t, start, queries, [&](const auto& batch) { return execute_reads(point, range, batch); });
        if (native) return t;
        VtabStats stats;
        if (!get_vtab_stats("subject", &stats)) throw std::runtime_error("missing strategy statistics");
        t.name = stats.strategy_name;
        t.bytes = stats.index_bytes;
        t.build_ns = stats.build_time_ns;
#ifdef PGM_PROFILE_SEEKS
        t.seek_calls = stats.seek_profile->calls;
        t.seek_ns = stats.seek_profile->ns;
#endif
        return t;
    });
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
        fs::path file = o.output / (o.mode == "cost" ? "cost_sessions.csv" : o.mode + ".csv");
        write_results(file, [&](std::ostream& out) {
            if (o.mode == "cost") cost_study(o, *ds, out);
            else if (o.mode == "trace") run_trace(o, *ds, out, time_trace);
            else planner_study(o, *ds, out);
        });
        std::cout << "SQLite " << sqlite3_libversion() << ", " << ds->name << ", n=" << ds->size()
                  << ", seed=" << o.seed << ", repeats=" << o.repeats << "\n" << file << '\n';
        return 0;
    } catch (const std::exception& ex) {
        std::cerr << "ERROR: " << ex.what() << '\n';
        return 1;
    }
}
