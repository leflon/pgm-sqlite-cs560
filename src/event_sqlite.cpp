#include "event_study.hpp"
#include "bench_support.hpp"

#include <charconv>
#include <chrono>
#include <memory>
#include <optional>
#include <string>

namespace eventstudy {
namespace {
using Clock = std::chrono::steady_clock;
using Database = std::unique_ptr<sqlite3, decltype(&sqlite3_close)>;
using Statement = std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)>;

Database open_database() {
    sqlite3* raw = nullptr;
    const int rc = sqlite3_open(":memory:", &raw);
    Database db(raw, sqlite3_close);
    check_sql(rc, db.get(), "open events database");
    return db;
}

Statement prepare(sqlite3* db, const std::string& sql) {
    sqlite3_stmt* raw = nullptr;
    const int rc = sqlite3_prepare_v2(db, sql.c_str(), -1, &raw, nullptr);
    Statement stmt(raw, sqlite3_finalize);
    check_sql(rc, db, sql);
    return stmt;
}

std::string query_plan(sqlite3* db, const std::string& sql) {
    auto stmt = prepare(db, "EXPLAIN QUERY PLAN " + sql);
    std::string detail;
    int rc;
    while ((rc = sqlite3_step(stmt.get())) == SQLITE_ROW) {
        if (!detail.empty()) detail += " | ";
        detail += reinterpret_cast<const char*>(sqlite3_column_text(stmt.get(), 3));
    }
    check_sql(rc, db, "explain events query");
    return detail;
}

std::string probability_literal(double p) {
    if (!(p >= 0.0 && p <= 1.0)) throw std::invalid_argument("likelihood must be between zero and one");
    // SQLite requires a floating-point SQL token even for probability zero or one.
    char literal[32];
    auto result = std::to_chars(literal, literal + sizeof(literal), p, std::chars_format::fixed, 15);
    if (result.ec != std::errc{}) throw std::runtime_error("could not format SQLite likelihood");
    return std::string(literal, result.ptr);
}

struct IntervalProbability {
    double lower, upper_given_lower;
};

std::string query(const Window& window, Path path, std::optional<IntervalProbability> probability) {
    std::string sql = "SELECT count(*), coalesce(sum(id),0) FROM events";
    if (path == Path::Time) sql += " INDEXED BY events_ts";
    if (path == Path::Device) sql += " INDEXED BY events_device";
    // Literals let a STAT4-enabled native planner inspect the same bounds as PGM.
    std::string lower = "ts >= " + std::to_string(window.lo);
    std::string upper = "ts < " + std::to_string(window.hi);
    if (probability) {
        // SQLite's range cost combines factors for both bounds. Their product is P(lo <= ts < hi).
        lower = "likelihood(" + lower + "," + probability_literal(probability->lower) + ")";
        upper = "likelihood(" + upper + "," + probability_literal(probability->upper_given_lower) + ")";
    }
    return sql + " WHERE " + lower + " AND " + upper +
           " AND device = " + std::to_string(window.device) + " AND error = 1";
}

class SqliteEngine final : public Engine {
public:
    explicit SqliteEngine(const std::vector<Event>& events) : db_(open_database()) {
        auto* db = db_.get();
        exec_sql(db, "CREATE TABLE events(ts INTEGER NOT NULL, device INTEGER NOT NULL, "
                     "error INTEGER NOT NULL, id INTEGER NOT NULL)");
        exec_sql(db, "BEGIN");
        {
            auto stmt = prepare(db, "INSERT INTO events VALUES (?1, ?2, ?3, ?4)");
            for (const auto& event : events) {
                check_sql(sqlite3_bind_int64(stmt.get(), 1, event.ts), db, "bind timestamp");
                check_sql(sqlite3_bind_int64(stmt.get(), 2, event.device), db, "bind device");
                check_sql(sqlite3_bind_int64(stmt.get(), 3, event.error), db, "bind error");
                check_sql(sqlite3_bind_int64(stmt.get(), 4, event.id), db, "bind event ID");
                check_sql(sqlite3_step(stmt.get()), db, "insert event");
                check_sql(sqlite3_reset(stmt.get()), db, "reset event insert");
            }
        }
        exec_sql(db, "CREATE INDEX events_ts ON events(ts)");
        exec_sql(db, "CREATE INDEX events_device ON events(device)");
        exec_sql(db, "ANALYZE");
        exec_sql(db, "COMMIT");
    }

    std::string version() const override {
        return std::string("SQLite ") + sqlite3_libversion() +
               (sqlite3_compileoption_used("ENABLE_STAT4") ? " ANALYZE STAT4" : " ANALYZE STAT1");
    }

    std::string explain(const Window& window, Path path) override {
        return access_path(query(window, path, std::nullopt));
    }

    Result run(const Window& window, Path path) override {
        return measure(window, path, std::nullopt);
    }

    bool supports_likelihood() const override { return true; }

    std::string explain_likelihood(const Window& window, double lower_probability, double upper_given_lower) override {
        return access_path(query(window, Path::Native, IntervalProbability{lower_probability, upper_given_lower}));
    }

    Result run_likelihood(const Window& window, double lower_probability, double upper_given_lower) override {
        return measure(window, Path::Native, IntervalProbability{lower_probability, upper_given_lower});
    }

private:
    std::string access_path(const std::string& sql) const {
        const auto detail = query_plan(db_.get(), sql);
        if (detail.find("INDEX events_ts ") != std::string::npos) return "time";
        if (detail.find("INDEX events_device ") != std::string::npos) return "device";
        if (detail.find("SCAN events") != std::string::npos) return "scan";
        return "other";
    }

    Result measure(const Window& window, Path path, std::optional<IntervalProbability> probability) {
        auto* db = db_.get();
        const auto start = Clock::now();
        auto stmt = prepare(db, query(window, path, probability));
        const auto ready = Clock::now();
        if (sqlite3_step(stmt.get()) != SQLITE_ROW)
            throw std::runtime_error(std::string("events aggregate failed: ") + sqlite3_errmsg(db));
        const auto matched = sqlite3_column_int64(stmt.get(), 0);
        const auto checksum = sqlite3_column_int64(stmt.get(), 1);
        if (sqlite3_step(stmt.get()) != SQLITE_DONE)
            throw std::runtime_error(std::string("events aggregate did not finish: ") + sqlite3_errmsg(db));
        const auto done = Clock::now();
        return {matched, checksum, std::chrono::duration_cast<std::chrono::nanoseconds>(ready - start).count(),
                std::chrono::duration_cast<std::chrono::nanoseconds>(done - ready).count()};
    }
    Database db_;
};
} // namespace

std::unique_ptr<Engine> make_engine(const std::vector<Event>& events) {
    return std::make_unique<SqliteEngine>(events);
}
} // namespace eventstudy
