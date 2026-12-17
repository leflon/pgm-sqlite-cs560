#include "event_study.hpp"
#include "duckdb.hpp"

#include <algorithm>
#include <chrono>
#include <numeric>
#include <stdexcept>

namespace eventstudy {
namespace {
using namespace duckdb;
using Clock = std::chrono::steady_clock;

// The two explicit paths are non-covering indexes of row offsets into the
// same input. The native baseline reads DuckDB's own table and ART indexes.
struct EventSource : TableFunctionInfo {
    explicit EventSource(const std::vector<Event>& input) : rows(input) {
        auto build = [&](std::vector<size_t>& index, int64_t Event::*key) {
            index.resize(rows.size());
            std::iota(index.begin(), index.end(), size_t{0});
            std::stable_sort(index.begin(), index.end(), [&](size_t a, size_t b) {
                return rows[a].*key < rows[b].*key;
            });
        };
        build(by_time, &Event::ts);
        build(by_device, &Event::device);
    }
    const std::vector<Event>& rows;
    std::vector<size_t> by_time, by_device;
    // One connection and a single worker run one query at a time.
    bool opened = false;
    Path opened_path = Path::Native;
};

struct Bound : FunctionData {
    Bound(shared_ptr<EventSource> source, Path path, int64_t low, int64_t high)
        : source(std::move(source)), path(path), low(low), high(high) {}
    shared_ptr<EventSource> source;
    Path path;
    int64_t low, high;
    unique_ptr<FunctionData> Copy() const override { return make_uniq<Bound>(source, path, low, high); }
    bool Equals(const FunctionData& other) const override {
        const auto& b = other.Cast<Bound>();
        return source == b.source && path == b.path && low == b.low && high == b.high;
    }
};

unique_ptr<FunctionData> bind_events(ClientContext&, TableFunctionBindInput& in,
                                     vector<LogicalType>& types, vector<string>& names) {
    const auto name = in.inputs[0].GetValue<string>();
    Path path;
    if (name == "time") path = Path::Time;
    else if (name == "device") path = Path::Device;
    else if (name == "load") path = Path::Native;
    else throw InvalidInputException("unknown event access path");
    auto source = shared_ptr_cast<TableFunctionInfo, EventSource>(in.table_function.function_info);
    types.assign(4, LogicalType::BIGINT);
    names = {"ts", "device", "error", "id"};
    return make_uniq<Bound>(std::move(source), path, in.inputs[1].GetValue<int64_t>(), in.inputs[2].GetValue<int64_t>());
}

struct Cursor : GlobalTableFunctionState {
    const std::vector<size_t>* offsets = nullptr;
    size_t pos = 0, end = 0;
};

unique_ptr<GlobalTableFunctionState> open_events(ClientContext&, TableFunctionInitInput& in) {
    const Bound& b = in.bind_data->Cast<Bound>();
    auto& source = *b.source;
    source.opened = true;
    source.opened_path = b.path;
    auto cur = make_uniq<Cursor>();
    if (b.path == Path::Native) {
        cur->end = source.rows.size();
        return cur;
    }
    const bool time = b.path == Path::Time;
    const auto& offsets = time ? source.by_time : source.by_device;
    const auto key = time ? &Event::ts : &Event::device;
    auto less = [&](size_t offset, int64_t value) { return source.rows[offset].*key < value; };
    auto first = std::lower_bound(offsets.begin(), offsets.end(), b.low, less);
    // Times are half-open intervals. Device is an equality, including all duplicates.
    auto last = time ? std::lower_bound(first, offsets.end(), b.high, less)
                     : std::upper_bound(first, offsets.end(), b.low,
                           [&](int64_t value, size_t offset) { return value < source.rows[offset].*key; });
    cur->offsets = &offsets;
    cur->pos = static_cast<size_t>(first - offsets.begin());
    cur->end = static_cast<size_t>(last - offsets.begin());
    return cur;
}

void read_events(ClientContext&, TableFunctionInput& in, DataChunk& out) {
    const auto& rows = in.bind_data->Cast<Bound>().source->rows;
    auto& cur = in.global_state->Cast<Cursor>();
    const size_t n = std::min<size_t>(STANDARD_VECTOR_SIZE, cur.end - cur.pos);
    auto* ts = FlatVector::GetData<int64_t>(out.data[0]);
    auto* device = FlatVector::GetData<int64_t>(out.data[1]);
    auto* error = FlatVector::GetData<int64_t>(out.data[2]);
    auto* id = FlatVector::GetData<int64_t>(out.data[3]);
    for (size_t i = 0; i < n; ++i) {
        const auto offset = cur.pos + i;
        const auto& row = rows[cur.offsets ? (*cur.offsets)[offset] : offset];
        ts[i] = row.ts;
        device[i] = row.device;
        error[i] = row.error;
        id[i] = row.id;
    }
    cur.pos += n;
    out.SetCardinality(n);
}

template<class T>
unique_ptr<T> checked(unique_ptr<T> result) {
    if (result->HasError()) throw std::runtime_error(result->GetError());
    return result;
}

std::string query(const Window& window, Path path) {
    auto low = std::to_string(window.lo), high = std::to_string(window.hi), dev = std::to_string(window.device);
    std::string table = "events";
    if (path == Path::Time) table = "event_rows('time'," + low + "," + high + ")";
    if (path == Path::Device) table = "event_rows('device'," + dev + "," + dev + ")";
    return "SELECT count(*), CAST(coalesce(sum(id),0) AS BIGINT) FROM " + table + " WHERE ts >= " + low +
           " AND ts < " + high + " AND device = " + dev + " AND error = 1";
}

class DuckEngine final : public Engine {
    DBConfig config;
    DuckDB db;
    Connection con;
    shared_ptr<EventSource> source;

    static DBConfig* single_thread(DBConfig& config) {
        config.options.maximum_threads = 1;
        return &config;
    }
    void verify_path(Path path) const {
        if (path != Path::Native && (!source->opened || source->opened_path != path))
            throw std::runtime_error("DuckDB did not use the requested sorted event index");
    }
public:
    explicit DuckEngine(const std::vector<Event>& events)
        : config(), db(nullptr, single_thread(config)), con(db), source(make_shared_ptr<EventSource>(events)) {
        if (std::string(DuckDB::LibraryVersion()) != "v1.4.3") throw std::runtime_error("expected DuckDB v1.4.3");
        TableFunction fn("event_rows", {LogicalType::VARCHAR, LogicalType::BIGINT, LogicalType::BIGINT},
                         read_events, bind_events, open_events);
        fn.function_info = source;
        std::unique_ptr<CreateFunctionInfo> info(new CreateTableFunctionInfo(std::move(fn)));
        con.context->RegisterFunction(*info);
        checked(con.Query("CREATE TABLE events AS SELECT * FROM event_rows('load',0,0)"));
        checked(con.Query("CREATE INDEX event_time ON events(ts)"));
        checked(con.Query("CREATE INDEX event_device ON events(device)"));
        checked(con.Query("ANALYZE events"));
    }
    std::string version() const override { return std::string("DuckDB ") + DuckDB::LibraryVersion(); }
    std::string explain(const Window& window, Path path) override {
        // ART/full-scan selection can happen at execution time in DuckDB.
        source->opened = false;
        auto result = checked(con.Query("EXPLAIN (ANALYZE, FORMAT JSON) " + query(window, path)));
        auto profile = result->GetValue(1, 0).GetValue<string>();
        verify_path(path);
        if (path == Path::Time) return "time";
        if (path == Path::Device) return "device";
        if (profile.find("\"Type\": \"Sequential Scan\"") != std::string::npos) return "scan";
        if (profile.find("\"Type\": \"Index Scan\"") != std::string::npos) return "index_unspecified";
        return "other";
    }
    Result run(const Window& window, Path path) override {
        source->opened = false;
        auto start = Clock::now();
        const auto sql = query(window, path);
        auto stmt = checked(con.Prepare(sql));
        auto ready = Clock::now();
        auto result = checked(stmt->Execute());
        auto row = result->Fetch();
        if (!row || row->size() != 1) throw std::runtime_error("missing DuckDB aggregate");
        auto matched = row->GetValue(0, 0).GetValue<int64_t>();
        auto checksum = row->GetValue(1, 0).GetValue<int64_t>();
        if (result->Fetch() || result->HasError()) throw std::runtime_error("DuckDB event aggregate failed");
        auto end = Clock::now();
        verify_path(path);
        return {matched, checksum, std::chrono::duration_cast<std::chrono::nanoseconds>(ready - start).count(),
                std::chrono::duration_cast<std::chrono::nanoseconds>(end - ready).count()};
    }
};
}  // namespace

std::unique_ptr<Engine> make_engine(const std::vector<Event>& rows) { return std::make_unique<DuckEngine>(rows); }
}  // namespace eventstudy
