#include "reuse_study.hpp"
#include "bench_support.hpp"

namespace reuse {
namespace {

class SqliteSession final : public Session {
public:
    SqliteSession(const Dataset& data, const study::Candidate& candidate, bool batch)
        : batch_(batch), osm_(data.is_osm) {
        // The driver registers this immutable snapshot once, outside setup timing.
        if (DatasetRegistry::get_dataset("reuse").get() != &data)
            throw std::logic_error("SQLite reuse session received an unregistered snapshot");
        replace_index(candidate);
    }

    void replace_index(const study::Candidate& candidate) override {
        if (point_) {
            point_.reset();
            exec_sql(db_.get(), "DROP TABLE subject");
        }
        exec_sql(db_.get(), "CREATE VIRTUAL TABLE subject USING pgm_vtab(" + candidate.strategy + "," +
                 std::to_string(candidate.parameter) + (batch_ ? ",mem:reuse,0,batch)" : ",mem:reuse,0)"));
        const char* sql = batch_ ? "SELECT val FROM subject WHERE probes=?1"
                              : osm_ ? "SELECT rowid FROM subject WHERE node_id=?1"
                                      : "SELECT val FROM subject WHERE key=?1";
        sqlite3_stmt* prepared = nullptr;
        int rc = sqlite3_prepare_v2(db_.get(), sql, -1, &prepared, nullptr);
        point_.reset(prepared);
        check_sql(rc, db_.get(), sql);
        VtabStats stats;
        if (!get_vtab_stats("subject", &stats)) throw std::runtime_error("missing SQLite reuse index statistics");
        bytes_ = stats.index_bytes;
    }

    size_t index_bytes() const override { return bytes_; }

    uint64_t read_batch(const int64_t* keys, size_t count) override {
        auto* stmt = point_.get();
        check_sql(sqlite3_reset(stmt), db_.get(), "reset batch");
        check_sql(sqlite3_bind_blob64(stmt, 1, keys, count * sizeof(*keys), SQLITE_TRANSIENT),
                  db_.get(), "bind batch");
        uint64_t checksum = 0;
        int rc;
        while ((rc = sqlite3_step(stmt)) == SQLITE_ROW)
            checksum += static_cast<uint64_t>(sqlite3_column_int64(stmt, 0)) + 1;
        check_sql(rc, db_.get(), "read batch");
        return checksum;
    }

    uint64_t read(const std::vector<Query>& queries) override {
        uint64_t checksum = 0;
        auto* point = point_.get();
        for (const Query& q : queries) {
            int rc = sqlite3_reset(point);
            if (rc != SQLITE_OK) check_sql(rc, db_.get(), "reset point query");
            rc = sqlite3_bind_int64(point, 1, q.a);
            if (rc != SQLITE_OK) check_sql(rc, db_.get(), "bind point query");
            while ((rc = sqlite3_step(point)) == SQLITE_ROW)
                checksum += static_cast<uint64_t>(sqlite3_column_int64(point, 0)) + 1;
            if (rc != SQLITE_DONE) check_sql(rc, db_.get(), "read point result");
        }
        return checksum;
    }

private:
    bool batch_, osm_;
    Db db_;
    std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)> point_{nullptr, sqlite3_finalize};
    size_t bytes_ = 0;
};

} // namespace

std::unique_ptr<Session> open_session(const Dataset& data, const study::Candidate& candidate, bool batch) {
    return std::make_unique<SqliteSession>(data, candidate, batch);
}

std::string engine_version() { return std::string("SQLite ") + sqlite3_libversion(); }

} // namespace reuse
