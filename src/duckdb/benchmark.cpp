#include "scan.hpp"

#include <iostream>

namespace {
using namespace study;
using namespace duckdb;

struct Session {
    DBConfig config;
    DuckDB db;
    Connection connection;

    explicit Session() : config(), db(nullptr, single_thread(config)), connection(db) {}
    static DBConfig* single_thread(DBConfig& config) {
        config.options.maximum_threads = 1;
        return &config;
    }
};

template<class T>
unique_ptr<T> checked(unique_ptr<T> result) {
    if (result->HasError()) throw std::runtime_error(result->GetError());
    return result;
}

uint64_t read_batch(PreparedStatement& point, PreparedStatement& range, const std::vector<Query>& queries) {
    uint64_t checksum = 0;
    for (const Query& q : queries) {
        const bool is_point = q.width == 1;
        auto result = checked(is_point ? point.Execute(q.a) : range.Execute(q.a, q.b));
        while (auto chunk = result->Fetch()) {
            auto* first = FlatVector::GetData<int64_t>(chunk->data[0]);
            auto* second = is_point ? nullptr : FlatVector::GetData<int64_t>(chunk->data[1]);
            for (idx_t i = 0; i < chunk->size(); ++i) {
                uint64_t value = static_cast<uint64_t>(first[i]);
                if (second) value ^= static_cast<uint64_t>(second[i]);
                checksum += value + 1;
            }
        }
        if (result->HasError()) throw std::runtime_error(result->GetError());
    }
    return checksum;
}

CostTiming measure_cost(const Dataset& ds, const Candidate& candidate, const CostQueries& queries) {
    Session session;
    auto& conn = session.connection;
    const bool build_native_index = candidate.strategy == "native_art" || candidate.strategy == "native_index";
    const bool native = build_native_index || candidate.strategy == "native_zonemap";
    shared_ptr<ScanSource> source;
    if (native) {
        // Like the input arrays, the native sorted table is populated before timing. ART construction is timed.
        source = make_shared_ptr<ScanSource>(ds, Candidate{"binary", 0});
        register_scan(conn, source);
        checked(conn.Query("CREATE TABLE subject AS SELECT * FROM pgm_scan()"));
    }
    CostTiming timing;
    auto start = Clock::now();
    if (native) {
        timing.name = candidate.strategy;
        if (build_native_index) {
            checked(conn.Query("CREATE INDEX subject_art ON subject(key)"));
            timing.build_ns = ns_since(start);
        }
    } else {
        source = make_shared_ptr<ScanSource>(ds, candidate);
        register_scan(conn, source);
        timing.name = source->index->name();
        timing.bytes = source->index->index_size_bytes();
        timing.build_ns = source->index->build_time_ns();
    }
    const std::string table = native ? "subject" : "pgm_scan()";
    auto point = checked(conn.Prepare("SELECT val FROM " + table + " WHERE key = ?"));
    auto range = checked(conn.Prepare("SELECT key, val FROM " + table + " WHERE key BETWEEN ? AND ? ORDER BY key"));
    time_reads(timing, start, queries, [&](const auto& batch) { return read_batch(*point, *range, batch); });
    if (!native && source->seeks != queries.points.size() + queries.ranges.size())
        throw std::runtime_error("DuckDB did not use a bounded index scan for every lookup");
#ifdef PGM_PROFILE_SEEKS
    if (!native) {
        timing.seek_calls = source->index->seek_profile->calls;
        timing.seek_ns = source->index->seek_profile->ns;
    }
#endif
    return timing;
}

TraceTiming measure_trace(const Dataset& ds, const Candidate& candidate, const WaySample& sample, size_t budget) {
    const auto start = Clock::now();
    Session session;
    auto source = make_shared_ptr<ScanSource>(ds, candidate);
    register_scan(session.connection, source);
    auto point = checked(session.connection.Prepare("SELECT lat, lon FROM pgm_scan() WHERE key = ?"));
    const auto ready = Clock::now();
    TraceTiming timing{source->index->name(), source->index->index_size_bytes(),
                       static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::nanoseconds>(ready - start).count())};
    if (timing.bytes > budget) return timing;
    for (const auto& ref : sample.references) {
        auto result = checked(point->Execute(ref.key));
        auto row = result->Fetch();
        if (!row || row->size() != 1 || row->GetValue(0, 0).GetValue<double>() != ref.latitude ||
            row->GetValue(1, 0).GetValue<double>() != ref.longitude || result->Fetch())
            throw std::runtime_error("incorrect coordinate lookup for node " + std::to_string(ref.key));
    }
    timing.read_ns = ns_since(ready);
    if (source->seeks != sample.references.size()) throw std::runtime_error("missing bounded OSM index scan");
    return timing;
}
} // namespace

int main(int argc, char** argv) {
    try {
        const std::string version = duckdb::DuckDB::LibraryVersion();
        if (version != "v1.4.3") throw std::runtime_error("expected DuckDB v1.4.3, got " + version);
        auto o = study::options(argc, argv, "results/duckdb-study");
        if (o.mode == "planner") throw std::invalid_argument("planner is a SQLite study; choose cost or trace for DuckDB");
        auto ds = study::dataset(o);
        if (!ds->size()) throw std::invalid_argument("study requires a nonempty dataset");
        auto file = o.output / (o.mode == "cost" ? "cost_sessions.csv" : "trace.csv");
        study::write_results(file, [&](std::ostream& out) {
            if (o.mode == "cost")
                study::run_cost(o, *ds, out, [&](const auto& candidate, const auto& queries) {
                    return measure_cost(*ds, candidate, queries);
                }, {{"native_zonemap", 0}, {"native_art", 0}});
            else
                study::run_trace(o, *ds, out, [&](const auto& candidate, const auto& sample, size_t budget) {
                    return measure_trace(*ds, candidate, sample, budget);
                });
        });
        std::cout << "DuckDB " << version << ", " << ds->name << ", n=" << ds->size()
                  << ", seed=" << o.seed << ", repeats=" << o.repeats << "\n" << file << '\n';
        return 0;
    } catch (const std::exception& ex) {
        std::cerr << "ERROR: " << ex.what() << '\n';
        return 1;
    }
}
