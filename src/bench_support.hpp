#pragma once

#include "pgm_vtab.hpp"
#include "workload.hpp"

#include <stdexcept>
#include <string>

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
