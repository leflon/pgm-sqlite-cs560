#include "dataset.hpp"
#include "hw_info.hpp"
#include "pgm_vtab.hpp"
#include "sqlite3.h"

#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <limits>
#include <memory>
#include <map>
#include <numeric>
#include <random>
#include <sstream>
#include <stdexcept>
#include <string>
#include <tuple>
#include <vector>

#if defined(__linux__)
#include <linux/perf_event.h>
#include <sys/ioctl.h>
#include <sys/syscall.h>
#include <unistd.h>
#endif

#ifndef PGM_INDEX_REVISION
#define PGM_INDEX_REVISION "unknown"
#endif
#ifndef SOSD_REVISION
#define SOSD_REVISION "unknown"
#endif

namespace fs = std::filesystem;
using Clock = std::chrono::steady_clock;

namespace {

struct Options {
    std::string dataset = "dense";
    std::string sosd_path = "data/fb_200M_uint64";
    size_t n = 1'000'000;
    size_t point_queries = 1'000'000;
    size_t range_queries = 10'000;
    size_t validation_n = 100'000;
    size_t validation_queries = 10'000;
    size_t osm_n = 0;
    std::string osm_path = "data/osm_dc_nodes.bin";
    std::string route_path = "data/osm_dc_routes.bin";
    std::string output_dir = "results";
    uint64_t seed = 5602025;
    bool run_osm = true;
    bool quick = false;
    bool cache_only = false;
};

void write_hardware_preamble(std::ostream& out, const HardwareInfo& hw) {
    out << "# machine: cpu=" << hw.cpu_brand
        << "; physical_cores=" << hw.physical_cores
        << "; logical_cores=" << hw.logical_cores
        << "; detected_l3_bytes=" << hw.l3_cache_bytes
        << "; effective_llc_bytes=" << hw.effective_llc_bytes
        << "; effective_llc=" << hw.llc_description
        << "; ram_bytes=" << hw.ram_bytes
        << "; os=" << hw.os_name << ' ' << hw.os_release << " (" << hw.arch << ')'
        << "; sqlite=" << hw.sqlite_version
        << "; pgm_index_rev=" << PGM_INDEX_REVISION
        << "; sosd_rev=" << SOSD_REVISION << '\n';
}

void usage(const char* argv0) {
    std::cerr
        << "Usage: " << argv0 << " [options]\n"
        << "  --dataset dense|sosd|wiki|osm     Primary benchmark data source (default dense)\n"
        << "  --sosd-path PATH                 SOSD binary file for --dataset sosd\n"
        << "  --n N                             Number of source keys (SOSD is evenly rank-sampled)\n"
        << "  --point-queries N                 Point workload size (default 1,000,000)\n"
        << "  --range-queries N                 Range workload size (default 10,000)\n"
        << "  --validation-n N                  Ground-truth validation subset (default 100,000)\n"
        << "  --validation-queries N            Point and range correctness samples each (default 10,000)\n"
        << "  --osm-path PATH                   Extracted OSM node binary path\n"
        << "  --route-path PATH                 OSM way-clustered route node ID path\n"
        << "  --output-dir PATH                 Results directory (default results)\n"
        << "  --quick                           Small smoke run; does not meet full workload target\n"
        << "  --cache-only                      Measure only Setup 2 and Setup 3/epsilon 64\n"
        << "  --no-osm                          Skip secondary OSM case study\n";
}

Options parse_options(int argc, char** argv) {
    Options o;
    for (int i = 1; i < argc; ++i) {
        const std::string arg = argv[i];
        auto need = [&](const char* opt) -> std::string {
            if (i + 1 >= argc) throw std::runtime_error(std::string("Missing value for ") + opt);
            return argv[++i];
        };
        if (arg == "--dataset") o.dataset = need("--dataset");
        else if (arg == "--sosd-path") o.sosd_path = need("--sosd-path");
        else if (arg == "--n") o.n = std::stoull(need("--n"));
        else if (arg == "--point-queries") o.point_queries = std::stoull(need("--point-queries"));
        else if (arg == "--range-queries") o.range_queries = std::stoull(need("--range-queries"));
        else if (arg == "--validation-n") o.validation_n = std::stoull(need("--validation-n"));
        else if (arg == "--validation-queries") o.validation_queries = std::stoull(need("--validation-queries"));
        else if (arg == "--osm-path") o.osm_path = need("--osm-path");
        else if (arg == "--route-path") o.route_path = need("--route-path");
        else if (arg == "--output-dir") o.output_dir = need("--output-dir");
        else if (arg == "--quick") o.quick = true;
        else if (arg == "--cache-only") o.cache_only = true;
        else if (arg == "--no-osm") o.run_osm = false;
        else if (arg == "--help" || arg == "-h") {
            usage(argv[0]);
            std::exit(0);
        } else {
            throw std::runtime_error("Unknown option: " + arg);
        }
    }
    if (o.quick) {
        o.n = std::min<size_t>(o.n, 20'000);
        o.point_queries = 1'000;
        o.range_queries = 100;
        o.validation_n = 1'000;
        o.validation_queries = 100;
    }
    return o;
}

void check_sql(int rc, sqlite3* db, const std::string& context) {
    if (rc != SQLITE_OK && rc != SQLITE_DONE && rc != SQLITE_ROW) {
        throw std::runtime_error(context + ": " + (db ? sqlite3_errmsg(db) : sqlite3_errstr(rc)));
    }
}

void exec_sql(sqlite3* db, const std::string& sql) {
    char* err = nullptr;
    const int rc = sqlite3_exec(db, sql.c_str(), nullptr, nullptr, &err);
    if (rc != SQLITE_OK) {
        std::string message = err ? err : sqlite3_errmsg(db);
        sqlite3_free(err);
        throw std::runtime_error("SQL failed [" + sql + "]: " + message);
    }
}

class Db {
public:
    Db() {
        check_sql(sqlite3_open(":memory:", &db_), db_, "open in-memory SQLite");
        sqlite3_busy_timeout(db_, 30'000);
        exec_sql(db_, "PRAGMA temp_store=MEMORY");
        exec_sql(db_, "PRAGMA journal_mode=OFF");
        exec_sql(db_, "PRAGMA synchronous=OFF");
        check_sql(register_pgm_vtab(db_), db_, "register pgm_vtab");
    }
    ~Db() { if (db_) sqlite3_close(db_); }
    Db(const Db&) = delete;
    Db& operator=(const Db&) = delete;
    sqlite3* get() const { return db_; }
private:
    sqlite3* db_ = nullptr;
};

struct Setup {
    int number;
    std::string name;
    std::string strategy;
    size_t epsilon;
    bool virtual_table;
};

const std::array<Setup, 8> kSetups{{
    {0, "floor", "floor", 0, true},
    {1, "binary", "binary", 0, true},
    {2, "btree", "btree", 0, true},
    {3, "pgm_eps16", "pgm", 16, true},
    {3, "pgm_eps64", "pgm", 64, true},
    {3, "pgm_eps256", "pgm", 256, true},
    {3, "pgm_eps1024", "pgm", 1024, true},
    {4, "native_sqlite", "native", 0, false},
}};

struct Query {
    int64_t a;
    int64_t b;
    size_t width;
};

struct Summary {
    double p50 = 0;
    double p95 = 0;
    double p99 = 0;
    double mean = 0;
    uint64_t total_ns = 0;
};

struct PerfMetrics {
    bool available = false;
    uint64_t llc_loads = 0;
    uint64_t llc_load_misses = 0;
    std::string status = "unavailable_not_linux";
};

class LLCPerfCounter {
public:
    LLCPerfCounter() {
#if defined(__linux__)
        loads_fd_ = open_event(PERF_COUNT_HW_CACHE_LL, PERF_COUNT_HW_CACHE_OP_READ,
                               PERF_COUNT_HW_CACHE_RESULT_ACCESS);
        misses_fd_ = open_event(PERF_COUNT_HW_CACHE_LL, PERF_COUNT_HW_CACHE_OP_READ,
                                PERF_COUNT_HW_CACHE_RESULT_MISS);
        if (loads_fd_ >= 0 && misses_fd_ >= 0) {
            available_ = true;
            status_ = "available";
        } else {
            status_ = "unavailable_errno_" + std::to_string(errno);
        }
#endif
    }
    ~LLCPerfCounter() {
#if defined(__linux__)
        if (loads_fd_ >= 0) close(loads_fd_);
        if (misses_fd_ >= 0) close(misses_fd_);
#endif
    }
    bool available() const { return available_; }
    const std::string& status() const { return status_; }
    void start() {
#if defined(__linux__)
        if (!available_) return;
        ioctl(loads_fd_, PERF_EVENT_IOC_RESET, 0);
        ioctl(misses_fd_, PERF_EVENT_IOC_RESET, 0);
        ioctl(loads_fd_, PERF_EVENT_IOC_ENABLE, 0);
        ioctl(misses_fd_, PERF_EVENT_IOC_ENABLE, 0);
#endif
    }
    PerfMetrics stop() {
        PerfMetrics result;
        result.status = status_;
#if defined(__linux__)
        if (!available_) return result;
        ioctl(loads_fd_, PERF_EVENT_IOC_DISABLE, 0);
        ioctl(misses_fd_, PERF_EVENT_IOC_DISABLE, 0);
        const ssize_t loads_bytes = read(loads_fd_, &result.llc_loads, sizeof(result.llc_loads));
        const ssize_t misses_bytes = read(misses_fd_, &result.llc_load_misses,
                                         sizeof(result.llc_load_misses));
        result.available = loads_bytes == sizeof(result.llc_loads) &&
                           misses_bytes == sizeof(result.llc_load_misses);
        if (!result.available) result.status = "unavailable_counter_read_error";
#endif
        return result;
    }
private:
#if defined(__linux__)
    static int open_event(uint64_t cache, uint64_t operation, uint64_t result) {
        struct perf_event_attr attr{};
        attr.size = sizeof(attr);
        attr.type = PERF_TYPE_HW_CACHE;
        attr.config = cache | (operation << 8) | (result << 16);
        attr.disabled = 1;
        attr.exclude_kernel = 1;
        attr.exclude_hv = 1;
        return static_cast<int>(syscall(SYS_perf_event_open, &attr, 0, -1, -1, 0));
    }
    int loads_fd_ = -1;
    int misses_fd_ = -1;
#endif
    bool available_ = false;
    std::string status_ = "unavailable_not_linux";
};

double percentile(const std::vector<uint64_t>& sorted, double p) {
    if (sorted.empty()) return 0;
    const size_t idx = static_cast<size_t>(std::ceil(p * static_cast<double>(sorted.size()))) - 1;
    return static_cast<double>(sorted[std::min(idx, sorted.size() - 1)]);
}

Summary summarize(std::vector<uint64_t> samples) {
    Summary s;
    if (samples.empty()) return s;
    std::sort(samples.begin(), samples.end());
    s.p50 = percentile(samples, 0.50);
    s.p95 = percentile(samples, 0.95);
    s.p99 = percentile(samples, 0.99);
    long double total = 0;
    for (auto ns : samples) total += ns;
    s.mean = static_cast<double>(total / samples.size());
    s.total_ns = static_cast<uint64_t>(total);
    return s;
}

std::vector<Query> make_point_workload(const Dataset& ds, size_t count, uint64_t seed) {
    std::mt19937_64 rng(seed);
    std::uniform_int_distribution<size_t> pick(0, ds.size() - 1);
    std::vector<Query> queries;
    queries.reserve(count);
    for (size_t i = 0; i < count; ++i) {
        const int64_t key = ds.keys[pick(rng)];
        queries.push_back({key, key, 1});
    }
    return queries;
}

std::vector<Query> make_range_workload(const Dataset& ds, size_t count, uint64_t seed) {
    std::mt19937_64 rng(seed);
    std::uniform_int_distribution<size_t> pick(0, ds.size() - 1);
    std::vector<Query> queries;
    queries.reserve(count);
    const size_t max_width = std::max<size_t>(10, ds.size() / 100);
    const double min_log = std::log(10.0);
    const double max_log = std::log(static_cast<double>(max_width));
    std::uniform_real_distribution<double> width_pick(min_log, max_log);
    for (size_t i = 0; i < count; ++i) {
        const size_t width = std::min(max_width, std::max<size_t>(10, static_cast<size_t>(std::llround(std::exp(width_pick(rng))))));
        const size_t start = pick(rng);
        const size_t end = std::min(ds.size() - 1, start + width - 1);
        queries.push_back({ds.keys[start], ds.keys[end], width});
    }
    return queries;
}

void create_vtable(sqlite3* db, const std::string& name, const Setup& setup, const std::string& data_id) {
    std::ostringstream sql;
    sql << "CREATE VIRTUAL TABLE \"" << name << "\" USING pgm_vtab("
        << setup.strategy << "," << setup.epsilon << ",mem:" << data_id << ")";
    exec_sql(db, sql.str());
}

void create_native_table(sqlite3* db, const std::string& vtab_name, bool osm = false) {
    const std::string key_column = osm ? "node_id" : "key";
    if (osm) {
        exec_sql(db, "CREATE TABLE native_data(node_id INTEGER NOT NULL, lat REAL NOT NULL, "
                     "lon REAL NOT NULL, val INTEGER NOT NULL)");
        exec_sql(db, "INSERT INTO native_data(node_id,lat,lon,val) SELECT node_id,lat,lon,rowid FROM \"" +
                     vtab_name + "\"");
    } else {
        exec_sql(db, "CREATE TABLE native_data(key INTEGER NOT NULL, val INTEGER NOT NULL)");
        exec_sql(db, "INSERT INTO native_data(key,val) SELECT key,val FROM \"" + vtab_name + "\"");
    }
    exec_sql(db, "CREATE INDEX native_key_idx ON native_data(" + key_column + ")");
}

void verify_virtual_table_is_read_only(sqlite3* db, const std::string& table,
                                       const std::string& dataset, bool osm,
                                       std::ofstream& readonly_csv) {
    const int before = sqlite3_total_changes(db);
    const std::string column = osm ? "node_id" : "key";
    const std::string sql = "UPDATE \"" + table + "\" SET " + column + "=" + column + " WHERE 0";
    char* err = nullptr;
    const int rc = sqlite3_exec(db, sql.c_str(), nullptr, nullptr, &err);
    const int after = sqlite3_total_changes(db);
    const std::string message = err ? err : "";
    sqlite3_free(err);
    if (rc == SQLITE_OK || before != after) {
        throw std::runtime_error("read-only virtual table accepted a write or changed total_changes: " + table);
    }
    readonly_csv << table << ',' << dataset << ',' << rc << ",\"" << message
                 << "\"," << before << ',' << after << ",REJECTED\n";
}

const std::vector<uint64_t>& expected_linear_point(const Dataset& ds, const Query& q) {
    using Key = std::pair<std::string, int64_t>;
    static std::map<Key, std::vector<uint64_t>> cache;
    const Key cache_key{ds.name, q.a};
    auto cached = cache.find(cache_key);
    if (cached != cache.end()) return cached->second;
    std::vector<uint64_t> out;
    for (size_t i = 0; i < ds.size(); ++i) {
        if (ds.keys[i] == q.a) {
            out.push_back(static_cast<uint64_t>(ds.is_osm ? i : ds.values[i]));
        }
    }
    return cache.emplace(cache_key, std::move(out)).first->second;
}

const std::vector<uint64_t>& expected_linear_range(const Dataset& ds, const Query& q) {
    using Key = std::tuple<std::string, int64_t, int64_t>;
    static std::map<Key, std::vector<uint64_t>> cache;
    const Key cache_key{ds.name, q.a, q.b};
    auto cached = cache.find(cache_key);
    if (cached != cache.end()) return cached->second;
    std::vector<uint64_t> out;
    for (size_t i = 0; i < ds.size(); ++i) {
        if (ds.keys[i] >= q.a && ds.keys[i] <= q.b) {
            out.push_back(static_cast<uint64_t>(ds.is_osm ? i : ds.values[i]));
        }
    }
    return cache.emplace(cache_key, std::move(out)).first->second;
}

std::vector<uint64_t> run_point_result(sqlite3* db, const Setup& setup, const std::string& table,
                                       int64_t key, bool osm) {
    const std::string sql = setup.virtual_table
        ? "SELECT " + std::string(osm ? "rowid" : "val") + " FROM \"" + table +
          "\" WHERE " + (osm ? "node_id" : "key") + "=?1"
        : "SELECT val FROM native_data WHERE " + std::string(osm ? "node_id" : "key") + "=?1";
    sqlite3_stmt* stmt = nullptr;
    check_sql(sqlite3_prepare_v2(db, sql.c_str(), -1, &stmt, nullptr), db, "prepare validation point");
    sqlite3_bind_int64(stmt, 1, key);
    std::vector<uint64_t> out;
    int rc;
    while ((rc = sqlite3_step(stmt)) == SQLITE_ROW) out.push_back(static_cast<uint64_t>(sqlite3_column_int64(stmt, 0)));
    check_sql(rc, db, "step validation point");
    sqlite3_finalize(stmt);
    return out;
}

std::vector<uint64_t> run_range_result(sqlite3* db, const Setup& setup, const std::string& table,
                                       int64_t lo, int64_t hi, bool osm) {
    const std::string sql = setup.virtual_table
        ? "SELECT " + std::string(osm ? "rowid" : "val") + " FROM \"" + table +
          "\" WHERE " + (osm ? "node_id" : "key") + " BETWEEN ?1 AND ?2 ORDER BY " +
          (osm ? "node_id" : "key")
        : "SELECT val FROM native_data WHERE " + std::string(osm ? "node_id" : "key") +
          " BETWEEN ?1 AND ?2 ORDER BY " + (osm ? "node_id" : "key");
    sqlite3_stmt* stmt = nullptr;
    check_sql(sqlite3_prepare_v2(db, sql.c_str(), -1, &stmt, nullptr), db, "prepare validation range");
    sqlite3_bind_int64(stmt, 1, lo);
    sqlite3_bind_int64(stmt, 2, hi);
    std::vector<uint64_t> out;
    int rc;
    while ((rc = sqlite3_step(stmt)) == SQLITE_ROW) out.push_back(static_cast<uint64_t>(sqlite3_column_int64(stmt, 0)));
    check_sql(rc, db, "step validation range");
    sqlite3_finalize(stmt);
    return out;
}

void validate_setup(sqlite3* db, const Setup& setup, const std::string& table,
                    const Dataset& ds, size_t query_count, uint64_t seed,
                    std::ofstream& validation_csv) {
    // The linear scan is the independent oracle. Validation finishes before any
    // timed workload starts, and a mismatch aborts the run rather than being logged.
    const auto points = make_point_workload(ds, query_count, seed);
    const auto ranges = make_range_workload(ds, query_count, seed + 1);
    for (size_t i = 0; i < query_count; ++i) {
        const auto& expected_point = expected_linear_point(ds, points[i]);
        const auto actual_point = run_point_result(db, setup, table, points[i].a, ds.is_osm);
        if (actual_point != expected_point) {
            throw std::runtime_error("point correctness mismatch in setup " + setup.name +
                                     " at validation query " + std::to_string(i));
        }
        const auto& expected_range = expected_linear_range(ds, ranges[i]);
        const auto actual_range = run_range_result(db, setup, table, ranges[i].a,
                                                   ranges[i].b, ds.is_osm);
        if (actual_range != expected_range) {
            throw std::runtime_error("range correctness mismatch in setup " + setup.name +
                                     " at validation query " + std::to_string(i));
        }
    }
    validation_csv << setup.name << ',' << ds.name << ',' << ds.size() << ','
                   << query_count << ',' << query_count << ",PASS,linear_scan\n";
    std::cout << "  correctness " << setup.name << ": PASS (" << query_count
              << " point + " << query_count << " range vs linear scan)\n";
}

void prepare_benchmark_statement(sqlite3* db, const Setup& setup, const std::string& table,
                                 bool point, bool osm, sqlite3_stmt** stmt) {
    std::string sql;
    if (setup.virtual_table) {
        sql = point
            ? "SELECT " + std::string(osm ? "rowid" : "val") + " FROM \"" + table +
              "\" WHERE " + (osm ? "node_id" : "key") + "=?1"
            : "SELECT " + std::string(osm ? "node_id,rowid" : "key,val") + " FROM \"" +
              table + "\" WHERE " + (osm ? "node_id" : "key") +
              " BETWEEN ?1 AND ?2 ORDER BY " + (osm ? "node_id" : "key");
    } else {
        sql = point
            ? "SELECT val FROM native_data WHERE " + std::string(osm ? "node_id" : "key") + "=?1"
            : "SELECT " + std::string(osm ? "node_id" : "key") +
              ",val FROM native_data WHERE " + (osm ? "node_id" : "key") +
              " BETWEEN ?1 AND ?2 ORDER BY " + (osm ? "node_id" : "key");
    }
    check_sql(sqlite3_prepare_v2(db, sql.c_str(), -1, stmt, nullptr), db, "prepare benchmark statement");
}

Summary benchmark_workload(sqlite3* db, const Setup& setup, const std::string& table,
                           const std::vector<Query>& queries, bool point, const std::string& data_name,
                           std::ofstream& raw_csv, std::ofstream& perf_csv, bool osm) {
    sqlite3_stmt* stmt = nullptr;
    prepare_benchmark_statement(db, setup, table, point, osm, &stmt);
    std::vector<uint64_t> samples;
    samples.reserve(queries.size());
    uint64_t checksum = 0;
    const bool count_llc = setup.number == 2 || setup.number == 3;
    LLCPerfCounter perf_counter;
    if (count_llc && perf_counter.available()) perf_counter.start();
    for (size_t i = 0; i < queries.size(); ++i) {
        sqlite3_reset(stmt);
        sqlite3_clear_bindings(stmt);
        sqlite3_bind_int64(stmt, 1, queries[i].a);
        if (!point) sqlite3_bind_int64(stmt, 2, queries[i].b);
        // Exclude statement preparation and parameter binding. Range latency
        // includes stepping through every result row, matching a caller that
        // consumes the full result set.
        const auto t0 = Clock::now();
        int rc;
        while ((rc = sqlite3_step(stmt)) == SQLITE_ROW) {
            if (point) checksum += static_cast<uint64_t>(sqlite3_column_int64(stmt, 0));
            else checksum += static_cast<uint64_t>(sqlite3_column_int64(stmt, 0)) ^
                             static_cast<uint64_t>(sqlite3_column_int64(stmt, 1));
        }
        const auto t1 = Clock::now();
        check_sql(rc, db, "execute benchmark query");
        const uint64_t ns = static_cast<uint64_t>(
            std::chrono::duration_cast<std::chrono::nanoseconds>(t1 - t0).count());
        samples.push_back(ns);
        raw_csv << data_name << ',' << setup.number << ',' << setup.name << ','
                << (point ? "point" : "range") << ',' << i << ','
                << queries[i].a << ',' << queries[i].b << ',' << queries[i].width << ','
                << ns << ',' << checksum << '\n';
    }
    if (count_llc) {
        const PerfMetrics metrics = perf_counter.stop();
        const double miss_rate = metrics.llc_loads
            ? static_cast<double>(metrics.llc_load_misses) / metrics.llc_loads : 0.0;
        perf_csv << data_name << ',' << setup.number << ',' << setup.name << ','
                 << (point ? "point" : "range") << ',' << queries.size() << ','
                 << (metrics.available ? std::to_string(metrics.llc_loads) : "") << ','
                 << (metrics.available ? std::to_string(metrics.llc_load_misses) : "") << ','
                 << (metrics.available ? std::to_string(miss_rate) : "") << ','
                 << metrics.status << '\n';
    }
    sqlite3_finalize(stmt);
    return summarize(std::move(samples));
}

Summary benchmark_select_parameter(sqlite3* db, const std::vector<Query>& queries,
                                   const std::string& data_name, std::ofstream& raw_csv) {
    // This isolates a minimal prepared-statement execution baseline for Amdahl's
    // estimate; it is not an SQLite-internal timer for index-lookup phases.
    sqlite3_stmt* stmt = nullptr;
    check_sql(sqlite3_prepare_v2(db, "SELECT ?1", -1, &stmt, nullptr), db,
              "prepare SELECT-parameter Amdahl baseline");
    std::vector<uint64_t> samples;
    samples.reserve(queries.size());
    uint64_t checksum = 0;
    for (size_t i = 0; i < queries.size(); ++i) {
        sqlite3_reset(stmt);
        sqlite3_clear_bindings(stmt);
        sqlite3_bind_int64(stmt, 1, queries[i].a);
        const auto t0 = Clock::now();
        const int rc = sqlite3_step(stmt);
        int64_t value = 0;
        int done_rc = SQLITE_ERROR;
        if (rc == SQLITE_ROW) {
            value = sqlite3_column_int64(stmt, 0);
            done_rc = sqlite3_step(stmt);
        }
        const auto t1 = Clock::now();
        check_sql(rc, db, "execute SELECT-parameter Amdahl baseline");
        if (rc != SQLITE_ROW) {
            throw std::runtime_error("SELECT-parameter Amdahl baseline returned no row");
        }
        check_sql(done_rc, db, "finish SELECT-parameter Amdahl baseline");
        if (done_rc != SQLITE_DONE) {
            throw std::runtime_error("SELECT-parameter Amdahl baseline returned multiple rows");
        }
        checksum += static_cast<uint64_t>(value);
        const uint64_t ns = static_cast<uint64_t>(
            std::chrono::duration_cast<std::chrono::nanoseconds>(t1 - t0).count());
        samples.push_back(ns);
        raw_csv << data_name << ",4,select_parameter_baseline,baseline," << i << ','
                << queries[i].a << ',' << queries[i].a << ",1," << ns << ',' << checksum << '\n';
    }
    sqlite3_finalize(stmt);
    return summarize(std::move(samples));
}

size_t query_scalar_size(sqlite3* db, const std::string& sql, const std::string& name) {
    sqlite3_stmt* stmt = nullptr;
    check_sql(sqlite3_prepare_v2(db, sql.c_str(), -1, &stmt, nullptr), db, "prepare dbstat query");
    size_t result = 0;
    int rc = sqlite3_step(stmt);
    if (rc == SQLITE_ROW) result = static_cast<size_t>(sqlite3_column_int64(stmt, 0));
    else check_sql(rc, db, "read dbstat");
    sqlite3_finalize(stmt);
    (void)name;
    return result;
}

void write_summary(std::ofstream& csv, const std::string& data_name, const Dataset& ds,
                   const Setup& setup, const Summary& point, const Summary& range,
                   const VtabStats* stats, size_t native_table_bytes, size_t native_index_bytes) {
    const size_t idx_bytes = setup.virtual_table && stats ? stats->index_bytes : native_index_bytes;
    const size_t total_bytes = setup.virtual_table
        ? ds.raw_data_bytes() + idx_bytes
        : native_table_bytes + native_index_bytes;
    const double index_pct = total_bytes ? 100.0 * idx_bytes / total_bytes : 0.0;
    csv << data_name << ',' << ds.name << ',' << ds.size() << ',' << setup.number << ','
        << setup.name << ',' << setup.epsilon << ',' << point.p50 << ',' << point.p95 << ','
        << point.p99 << ',' << point.mean << ',' << point.total_ns << ','
        << range.p50 << ',' << range.p95 << ',' << range.p99 << ',' << range.mean << ','
        << range.total_ns << ',' << idx_bytes << ',' << total_bytes << ',' << index_pct << ','
        << (stats ? stats->segment_count_l0 : 0) << ','
        << (stats ? stats->total_segments : 0) << ','
        << (stats ? stats->segment_sizeof : 0) << ','
        << (stats ? stats->tree_height : 0) << ','
        << (stats ? stats->build_time_ns : 0) << ','
        << native_table_bytes << ',' << native_index_bytes << '\n';
}

void run_benchmark_for_dataset(const std::shared_ptr<Dataset>& ds, const std::string& data_id,
                               const Options& options, const HardwareInfo& hw,
                               std::ofstream& summary_csv, std::ofstream& raw_csv,
                               std::ofstream& validation_csv, std::ofstream& amdahl_csv,
                               std::ofstream& readonly_csv, std::ofstream& perf_csv) {
    if (ds->size() == 0) throw std::runtime_error("Dataset is empty: " + ds->name);
    DatasetRegistry::register_dataset(data_id, ds);
    std::cout << "\nDataset " << ds->name << " (" << ds->size() << " keys), "
              << hw.to_summary_string() << "\n";

    // Setup 0 is valid only for dense arithmetic keys. Binary, B-tree, and PGM compare on
    // every sorted input, including real SOSD and OSM datasets.
    std::vector<Setup> setups;
    const bool dense = ds->name.find("uniform_dense") != std::string::npos ||
                       ds->name == "dense" || ds->name.find("dense:") == 0;
    for (const auto& setup : kSetups) {
        if (setup.number == 0 && !dense) continue;
        if (setup.number == 3 && ds->size() > std::numeric_limits<uint32_t>::max()) continue;
        if (options.cache_only && !(setup.number == 2 || (setup.number == 3 && setup.epsilon == 64))) continue;
        setups.push_back(setup);
    }

    // Construct each workload once so every setup sees identical keys and ranges.
    const auto points = make_point_workload(*ds, options.point_queries, options.seed);
    const auto ranges = make_range_workload(*ds, options.range_queries, options.seed + 9);
    Summary native_point_summary;
    Summary native_range_summary;
    Summary baseline_summary;
    Summary pgm64_point_summary;
    bool have_native_summaries = false;
    bool have_pgm64_summary = false;
    for (const auto& setup : setups) {
        Db db;
        const std::string table = "v_" + setup.name;
        if (setup.virtual_table) create_vtable(db.get(), table, setup, data_id);
        if (!setup.virtual_table) {
            // Setup is materialized once before timing; all measured native queries are SELECT-only.
            create_vtable(db.get(), "v_binary", Setup{1, "binary", "binary", 0, true}, data_id);
            create_native_table(db.get(), "v_binary", ds->is_osm);
        }
        if (setup.virtual_table) {
            verify_virtual_table_is_read_only(db.get(), table, ds->name, ds->is_osm, readonly_csv);
        }

        const size_t validation_n = std::min(options.validation_n, ds->size());
        std::shared_ptr<Dataset> validation_ds;
        if (validation_n == ds->size()) {
            validation_ds = ds;
        } else {
            validation_ds = std::make_shared<Dataset>();
            validation_ds->name = ds->name + "_validation";
            validation_ds->keys.assign(ds->keys.begin(), ds->keys.begin() + validation_n);
            if (!ds->is_osm) {
                validation_ds->values.assign(ds->values.begin(), ds->values.begin() + validation_n);
            }
            validation_ds->lats.assign(ds->lats.begin(), ds->lats.begin() + std::min(validation_n, ds->lats.size()));
            validation_ds->lons.assign(ds->lons.begin(), ds->lons.begin() + std::min(validation_n, ds->lons.size()));
            validation_ds->is_osm = ds->is_osm;
            // For a strict ground-truth subset, rebuild the setup against this subset.
            DatasetRegistry::register_dataset(data_id + "_validation", validation_ds);
            Db validation_db;
            const std::string validation_table = "validation_" + setup.name;
            if (setup.virtual_table) {
                create_vtable(validation_db.get(), validation_table, setup, data_id + "_validation");
                verify_virtual_table_is_read_only(validation_db.get(), validation_table,
                                                  validation_ds->name, validation_ds->is_osm,
                                                  readonly_csv);
            } else {
                create_vtable(validation_db.get(), "validation_binary",
                              Setup{1, "binary", "binary", 0, true}, data_id + "_validation");
                create_native_table(validation_db.get(), "validation_binary", validation_ds->is_osm);
            }
            validate_setup(validation_db.get(), setup, validation_table, *validation_ds,
                           options.validation_queries, options.seed + 100, validation_csv);
        }
        if (validation_n == ds->size()) {
            validate_setup(db.get(), setup, table, *ds, options.validation_queries,
                           options.seed + 100, validation_csv);
        }

        size_t native_table_bytes = 0;
        size_t native_index_bytes = 0;
        if (!setup.virtual_table) {
            native_table_bytes = query_scalar_size(db.get(),
                "SELECT COALESCE(SUM(pgsize),0) FROM dbstat WHERE name='native_data'", "native_data");
            native_index_bytes = query_scalar_size(db.get(),
                "SELECT COALESCE(SUM(pgsize),0) FROM dbstat WHERE name='native_key_idx'", "native_key_idx");
        }

        VtabStats stats;
        const bool have_stats = setup.virtual_table && get_vtab_stats(table, &stats);
        const int changes_before_queries = sqlite3_total_changes(db.get());
        Summary point_summary = benchmark_workload(db.get(), setup, table, points, true,
                                                   ds->name, raw_csv, perf_csv, ds->is_osm);
        Summary range_summary = benchmark_workload(db.get(), setup, table, ranges, false,
                                                   ds->name, raw_csv, perf_csv, ds->is_osm);
        const int changes_after_queries = sqlite3_total_changes(db.get());
        if (changes_before_queries != changes_after_queries) {
            throw std::runtime_error("A timed SELECT workload changed SQLite's total_changes counter");
        }
        write_summary(summary_csv, ds->name, *ds, setup, point_summary, range_summary,
                      have_stats ? &stats : nullptr, native_table_bytes, native_index_bytes);
        if (setup.number == 4) {
            native_point_summary = point_summary;
            native_range_summary = range_summary;
            baseline_summary = benchmark_select_parameter(db.get(), points, ds->name, raw_csv);
            have_native_summaries = true;
        }
        if (setup.number == 3 && setup.epsilon == 64) {
            pgm64_point_summary = point_summary;
            have_pgm64_summary = true;
        }
        std::cout << "  setup " << setup.name << ": point p50/p99="
                  << point_summary.p50 << "/" << point_summary.p99
                  << " ns, range p50/p99=" << range_summary.p50 << "/" << range_summary.p99
                  << " ns, index bytes=" << (have_stats ? stats.index_bytes : native_index_bytes)
                  << "\n";

        if (setup.virtual_table && have_stats) {
            std::ofstream stats_json(fs::path(options.output_dir) / (setup.name + "_stats.json"));
            stats_json << "{\n"
                       << "  \"hardware\": " << hw.to_json() << ",\n"
                       << "  \"pgm_index_revision\": \"" << PGM_INDEX_REVISION << "\",\n"
                       << "  \"sosd_revision\": \"" << SOSD_REVISION << "\",\n"
                       << "  \"dataset\": \"" << ds->name << "\",\n"
                       << "  \"table\": \"" << stats.table_name << "\",\n"
                       << "  \"strategy\": \"" << stats.strategy_name << "\",\n"
                       << "  \"rows\": " << stats.num_rows << ",\n"
                       << "  \"raw_data_bytes\": " << stats.raw_data_bytes << ",\n"
                       << "  \"index_bytes\": " << stats.index_bytes << ",\n"
                       << "  \"segment_count_level0\": " << stats.segment_count_l0 << ",\n"
                       << "  \"total_segments_all_levels\": " << stats.total_segments << ",\n"
                       << "  \"segment_size_bytes\": " << stats.segment_sizeof << ",\n"
                       << "  \"height\": " << stats.tree_height << ",\n"
                       << "  \"build_time_ns\": " << stats.build_time_ns << "\n}\n";
        }
    }

    if (have_native_summaries && have_pgm64_summary) {
        const double native_mean = native_point_summary.mean;
        const double baseline_mean = baseline_summary.mean;
        const double x = native_mean > 0 ? (native_mean - baseline_mean) / native_mean : 0;
        const double ceiling = (x < 1.0 && x >= 0.0) ? 1.0 / (1.0 - x) : 0;
        const double pgm_speedup = pgm64_point_summary.mean > 0
            ? native_mean / pgm64_point_summary.mean : 0;
        const bool exceeds = pgm_speedup > ceiling && ceiling > 0;
        amdahl_csv << ds->name << ',' << ds->size() << ',' << native_mean << ','
                   << baseline_mean << ',' << x << ',' << ceiling << ','
                   << pgm64_point_summary.mean << ',' << pgm_speedup << ','
                   << (exceeds ? "INVESTIGATE" : "within_proxy_ceiling") << '\n';
        std::cout << "  Amdahl proxy: x=" << x << ", ceiling=" << ceiling
                  << "x, measured PGM-e64/native speedup=" << pgm_speedup
                  << (exceeds ? " (exceeds proxy; investigate)" : "") << "\n";
    }
}

void run_osm_case(const Options& options, const HardwareInfo& hw,
                  std::ofstream& summary_csv, std::ofstream& raw_csv,
                  std::ofstream& validation_csv) {
    if (!fs::exists(options.osm_path)) {
        std::cout << "\nOSM case skipped: missing " << options.osm_path
                  << " (run scripts/download_data.sh and scripts/prepare_osm.py)\n";
        return;
    }
    auto osm = Dataset::load_osm_binary(options.osm_path, options.osm_n);
    const std::string data_id = "osm_nodes";
    DatasetRegistry::register_dataset(data_id, osm);
    std::cout << "\nOSM applied case: " << osm->size() << " nodes; "
              << hw.to_summary_string() << "\n";

    std::vector<int64_t> route_ids;
    if (fs::exists(options.route_path)) {
        std::ifstream in(options.route_path, std::ios::binary);
        uint64_t routes = 0, per_route = 0;
        in.read(reinterpret_cast<char*>(&routes), sizeof(routes));
        in.read(reinterpret_cast<char*>(&per_route), sizeof(per_route));
        route_ids.resize(static_cast<size_t>(routes * per_route));
        in.read(reinterpret_cast<char*>(route_ids.data()),
                static_cast<std::streamsize>(route_ids.size() * sizeof(int64_t)));
    }
    if (route_ids.empty()) {
        std::cout << "  OSM route workload unavailable (no extracted way references)\n";
        return;
    }

    Db db;
    create_vtable(db.get(), "osm_pgm", Setup{3, "pgm_eps64", "pgm", 64, true}, data_id);
    // This route workload is a separate sequential/clustered set of way references;
    // correctness is checked against each node ID's source record.
    sqlite3_stmt* stmt = nullptr;
    check_sql(sqlite3_prepare_v2(db.get(),
        "SELECT lat,lon FROM osm_pgm WHERE node_id=?1", -1, &stmt, nullptr), db.get(), "prepare OSM route lookup");
    size_t hits = 0;
    uint64_t checksum = 0;
    std::ofstream route_raw(fs::path(options.output_dir) / "osm_route_raw.csv");
    write_hardware_preamble(route_raw, hw);
    route_raw << "case,route_lookup,node_id,lat,lon,latency_ns,found\n";
    const size_t n_route = std::min<size_t>(route_ids.size(), 100'000);
    std::vector<uint64_t> latencies;
    latencies.reserve(n_route);
    for (size_t i = 0; i < n_route; ++i) {
        sqlite3_reset(stmt);
        sqlite3_clear_bindings(stmt);
        sqlite3_bind_int64(stmt, 1, route_ids[i]);
        const auto t0 = Clock::now();
        const int rc = sqlite3_step(stmt);
        const auto t1 = Clock::now();
        check_sql(rc, db.get(), "execute OSM route lookup");
        const uint64_t ns = static_cast<uint64_t>(
            std::chrono::duration_cast<std::chrono::nanoseconds>(t1 - t0).count());
        const bool found = rc == SQLITE_ROW;
        double lat = 0, lon = 0;
        if (found) {
            lat = sqlite3_column_double(stmt, 0);
            lon = sqlite3_column_double(stmt, 1);
            const auto expected = std::lower_bound(osm->keys.begin(), osm->keys.end(), route_ids[i]);
            if (expected == osm->keys.end() || *expected != route_ids[i]) {
                throw std::runtime_error("OSM route lookup returned a node absent from the source dataset");
            }
            const size_t expected_idx = static_cast<size_t>(expected - osm->keys.begin());
            if (lat != osm->lats[expected_idx] || lon != osm->lons[expected_idx]) {
                throw std::runtime_error("OSM route lookup returned coordinates that differ from source data");
            }
            checksum += static_cast<uint64_t>((lat + 90.0) * 1e7) ^ static_cast<uint64_t>((lon + 180.0) * 1e7);
            ++hits;
        } else {
            throw std::runtime_error("OSM route reference did not resolve to a node");
        }
        latencies.push_back(ns);
        route_raw << "osm_dc," << i << ',' << route_ids[i] << ',' << lat << ',' << lon << ','
                  << ns << ',' << (found ? 1 : 0) << '\n';
    }
    sqlite3_finalize(stmt);

    // Contiguous node-ID blocks emulate region/tile loading; report the distribution of
    // actual returned rows rather than assuming sparse OSM IDs are dense.
    std::mt19937_64 rng(options.seed + 42);
    std::uniform_int_distribution<size_t> pick(0, osm->size() - 1);
    sqlite3_stmt* range_stmt = nullptr;
    check_sql(sqlite3_prepare_v2(db.get(),
        "SELECT node_id FROM osm_pgm WHERE node_id BETWEEN ?1 AND ?2 ORDER BY node_id", -1, &range_stmt, nullptr),
        db.get(), "prepare OSM range query");
    std::ofstream osm_ranges(fs::path(options.output_dir) / "osm_range_raw.csv");
    write_hardware_preamble(osm_ranges, hw);
    osm_ranges << "case,query,lower_id,upper_id,rows,latency_ns\n";
    const size_t n_ranges = 10'000;
    std::vector<uint64_t> range_ns;
    range_ns.reserve(n_ranges);
    for (size_t q = 0; q < n_ranges; ++q) {
        const size_t pos = pick(rng);
        const size_t end = std::min(osm->size() - 1, pos + 999);
        const int64_t lo = osm->keys[pos];
        const int64_t hi = osm->keys[end];
        sqlite3_reset(range_stmt);
        sqlite3_clear_bindings(range_stmt);
        sqlite3_bind_int64(range_stmt, 1, lo);
        sqlite3_bind_int64(range_stmt, 2, hi);
        size_t rows = 0;
        const auto t0 = Clock::now();
        int rc;
        while ((rc = sqlite3_step(range_stmt)) == SQLITE_ROW) ++rows;
        const auto t1 = Clock::now();
        check_sql(rc, db.get(), "execute OSM range query");
        const auto expected_begin = std::lower_bound(osm->keys.begin(), osm->keys.end(), lo);
        const auto expected_end = std::upper_bound(osm->keys.begin(), osm->keys.end(), hi);
        const size_t expected_rows = static_cast<size_t>(expected_end - expected_begin);
        if (rows != expected_rows) {
            throw std::runtime_error("OSM node-ID range result count differs from source dataset");
        }
        const uint64_t ns = static_cast<uint64_t>(
            std::chrono::duration_cast<std::chrono::nanoseconds>(t1 - t0).count());
        range_ns.push_back(ns);
        osm_ranges << "osm_dc," << q << ',' << lo << ',' << hi << ',' << rows << ',' << ns << '\n';
    }
    sqlite3_finalize(range_stmt);

    const Summary point = summarize(std::move(latencies));
    const Summary range = summarize(std::move(range_ns));
    validation_csv << "osm_route_pgm_eps64,osm_dc_route_clustered," << osm->size() << ','
                   << n_route << ",0,PASS,source_node_coordinates\n";
    validation_csv << "osm_range_pgm_eps64,osm_dc_node_id_ranges," << osm->size()
                   << ",0," << n_ranges << ",PASS,source_key_range_cardinality\n";
    Setup setup{3, "pgm_eps64", "pgm", 64, true};
    VtabStats stats;
    get_vtab_stats("osm_pgm", &stats);
    write_summary(summary_csv, "osm_dc_route_clustered", *osm, setup, point, range, &stats, 0, 0);
    std::cout << "  OSM route IDs found " << hits << '/' << n_route
              << "; clustered point p50/p99=" << point.p50 << "/" << point.p99
              << " ns; 10,000 ID-block ranges p50/p99=" << range.p50 << "/" << range.p99
              << " ns; checksum=" << checksum << "\n";
}

void write_json_metadata(const fs::path& path, const HardwareInfo& hw,
                         const Options& options, const std::string& validation_status) {
    std::ofstream out(path);
    out << "{\n"
        << "  \"hardware\": " << hw.to_json() << ",\n"
        << "  \"dependencies\": {\"pgm_index_revision\": \"" << PGM_INDEX_REVISION
        << "\", \"sosd_revision\": \"" << SOSD_REVISION
        << "\", \"sqlite_version\": \"" << hw.sqlite_version << "\"},\n"
        << "  \"run\": {\n"
        << "    \"dataset\": \"" << options.dataset << "\",\n"
        << "    \"requested_n\": " << options.n << ",\n"
        << "    \"point_queries\": " << options.point_queries << ",\n"
        << "    \"range_queries\": " << options.range_queries << ",\n"
        << "    \"validation_subset_n\": " << options.validation_n << ",\n"
        << "    \"validation_queries_each\": " << options.validation_queries << ",\n"
        << "    \"seed\": " << options.seed << ",\n"
        << "    \"validation_status\": \"" << validation_status << "\",\n"
        << "    \"writes_during_timed_queries\": 0,\n"
        << "    \"perf_note\": \"" << hw.perf_notes << "\"\n"
        << "  }\n"
        << "}\n";
}

} // namespace

int main(int argc, char** argv) {
    try {
        const Options options = parse_options(argc, argv);
        fs::create_directories(options.output_dir);
        fs::create_directories(fs::path(options.output_dir) / "raw");
        HardwareInfo hw = HardwareInfo::detect();
        std::cout << "PGM-index / SQLite read-only virtual-table benchmark\n"
                  << hw.to_summary_string() << "\n"
                  << "Linux perf_events: " << (hw.linux_perf_available ? "available" : "unavailable")
                  << " (" << hw.perf_notes << ")\n";

        std::ofstream summary(fs::path(options.output_dir) / "summary.csv");
        write_hardware_preamble(summary, hw);
        summary << "dataset,source,n,setup,setup_name,epsilon,point_p50_ns,point_p95_ns,point_p99_ns,"
                   "point_mean_ns,point_total_ns,range_p50_ns,range_p95_ns,range_p99_ns,range_mean_ns,"
                   "range_total_ns,index_bytes,total_bytes,index_percent,pgm_level0_segments,"
                   "pgm_total_segments,pgm_segment_bytes,pgm_height,build_time_ns,native_table_page_bytes,"
                   "native_index_page_bytes\n";
        std::ofstream raw(fs::path(options.output_dir) / "raw" / "query_latencies.csv");
        write_hardware_preamble(raw, hw);
        raw << "dataset,setup,setup_name,query_type,query_id,key_or_lo,hi,requested_width,latency_ns,checksum\n";
        std::ofstream validation(fs::path(options.output_dir) / "correctness.csv");
        write_hardware_preamble(validation, hw);
        validation << "setup,dataset,n,point_queries,range_queries,status,ground_truth\n";
        std::ofstream amdahl(fs::path(options.output_dir) / "amdahl.csv");
        write_hardware_preamble(amdahl, hw);
        amdahl << "dataset,n,native_point_mean_ns,select_parameter_mean_ns,index_fraction_proxy,"
                  "speedup_ceiling_proxy,pgm_eps64_point_mean_ns,measured_native_over_pgm_speedup,"
                  "check_status\n";
        std::ofstream readonly(fs::path(options.output_dir) / "readonly.csv");
        write_hardware_preamble(readonly, hw);
        readonly << "table,dataset,sqlite_rc,error_message,total_changes_before,total_changes_after,status\n";
        std::ofstream perf(fs::path(options.output_dir) / "perf_metrics.csv");
        write_hardware_preamble(perf, hw);
        perf << "dataset,setup,setup_name,query_type,query_count,llc_loads,llc_load_misses,"
                "misses_per_load,status\n";

        std::shared_ptr<Dataset> ds;
        if (options.dataset == "dense") {
            ds = Dataset::make_uniform_dense(options.n, 42);
        } else if (options.dataset == "sosd" || options.dataset == "wiki") {
            const std::string path = options.dataset == "wiki" ? options.sosd_path : options.sosd_path;
            ds = Dataset::load_sosd_binary(path, options.n, true);
        } else if (options.dataset == "osm") {
            ds = Dataset::load_osm_binary(options.osm_path, options.n);
        } else {
            throw std::runtime_error("Unsupported dataset: " + options.dataset);
        }

        run_benchmark_for_dataset(ds, "benchmark_main", options, hw, summary, raw, validation,
                                  amdahl, readonly, perf);
        if (options.run_osm) {
            run_osm_case(options, hw, summary, raw, validation);
        }

        summary.flush();
        raw.flush();
        validation.flush();
        amdahl.flush();
        readonly.flush();
        perf.flush();
        write_json_metadata(fs::path(options.output_dir) / "metadata.json", hw, options, "PASS");
        std::cout << "\nCompleted. Results: " << options.output_dir
                  << "\nTimed query workloads performed zero writes.\n";
        return 0;
    } catch (const std::exception& ex) {
        std::cerr << "ERROR: " << ex.what() << '\n';
        return 1;
    }
}
