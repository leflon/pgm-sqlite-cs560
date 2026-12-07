#pragma once

#include "pgm_vtab.hpp"

#include <algorithm>
#include <cmath>
#include <random>
#include <stdexcept>
#include <string>
#include <vector>

inline void check_sql(int rc, sqlite3* db, const std::string& context) {
    if (rc != SQLITE_OK && rc != SQLITE_DONE && rc != SQLITE_ROW) {
        throw std::runtime_error(context + ": " + (db ? sqlite3_errmsg(db) : sqlite3_errstr(rc)));
    }
}

inline void exec_sql(sqlite3* db, const std::string& sql) {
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

struct Query {
    int64_t a;
    int64_t b;
    size_t width;
};

inline std::vector<Query> make_point_workload(const Dataset& ds, size_t count, uint64_t seed) {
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

inline std::vector<Query> make_range_workload(const Dataset& ds, size_t count, uint64_t seed) {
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
