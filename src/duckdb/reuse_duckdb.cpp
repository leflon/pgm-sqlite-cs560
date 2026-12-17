#include "reuse_study.hpp"
#include "scan.hpp"
#include "lookup_batch.hpp"

namespace reuse {
namespace {

// The bound parameter carries one entire request, in probe order. A
// separate cursor per execution lets a duplicate run span several chunks.
namespace batched {
using namespace duckdb;
struct Binding : FunctionData {
    shared_ptr<ScanSource> source;
    Value probes;
    Binding(shared_ptr<ScanSource> s, Value p) : source(std::move(s)), probes(std::move(p)) {}
    unique_ptr<FunctionData> Copy() const override { return make_uniq<Binding>(source, probes); }
    bool Equals(const FunctionData& other) const override {
        auto& b = other.Cast<Binding>();
        return source == b.source && probes == b.probes;
    }
};
struct State : GlobalTableFunctionState {
    LookupBatch cursor;
};
unique_ptr<FunctionData> bind(ClientContext&, TableFunctionBindInput& input,
                              vector<LogicalType>& types, vector<string>& names) {
    types = {LogicalType::BIGINT};
    names = {"val"};
    return make_uniq<Binding>(shared_ptr_cast<TableFunctionInfo, ScanSource>(input.table_function.function_info),
                              input.inputs.at(0));
}
unique_ptr<GlobalTableFunctionState> init(ClientContext&, TableFunctionInitInput& input) {
    const auto& blob = StringValue::Get(input.bind_data->Cast<Binding>().probes);
    auto state = make_uniq<State>();
    state->cursor.assign(blob.data(), blob.size());
    return std::move(state);
}
void scan(ClientContext&, TableFunctionInput& input, DataChunk& out) {
    auto& source = *input.bind_data->Cast<Binding>().source;
    auto& cursor = input.global_state->Cast<State>().cursor;
    const auto start = cursor.next;
    auto* values = FlatVector::GetData<int64_t>(out.data[0]);
    size_t count = 0, row;
    while (count < STANDARD_VECTOR_SIZE && cursor.pop(source.data, *source.index, row))
        values[count++] = source.data.values[row];
    source.seeks += cursor.next - start;
    out.SetCardinality(count);
}
void install(Connection& connection, const shared_ptr<ScanSource>& source) {
    TableFunction fn("pgm_batch", {LogicalType::BLOB}, scan, bind, init);
    fn.function_info = source;
    std::unique_ptr<CreateFunctionInfo> info(new CreateTableFunctionInfo(std::move(fn)));
    connection.context->RegisterFunction(*info);
}
} // namespace batched

class DuckSession final : public Session {
public:
    DuckSession(const Dataset& data, const study::Candidate& candidate, bool batch)
        : db_(nullptr, single_thread(config_)), connection_(db_),
          source_(duckdb::make_shared_ptr<ScanSource>(data, candidate)) {
        if (batch) batched::install(connection_, source_);
        else register_scan(connection_, source_);
        point_ = connection_.Prepare(batch ? "SELECT val FROM pgm_batch(?)" :
                                             "SELECT val FROM pgm_scan() WHERE key = ?");
        if (point_->HasError()) throw std::runtime_error(point_->GetError());
    }

    size_t index_bytes() const override { return source_->index->index_size_bytes(); }
    void replace_index(const study::Candidate& candidate) override {
        source_->replace_index(candidate);
    }

    uint64_t read_batch(const int64_t* keys, size_t count) override {
        const auto before = source_->seeks;
        auto result = point_->Execute(duckdb::Value::BLOB(reinterpret_cast<const uint8_t*>(keys), count * sizeof(*keys)));
        if (result->HasError()) throw std::runtime_error(result->GetError());
        uint64_t checksum = 0;
        while (auto chunk = result->Fetch()) {
            auto values = duckdb::FlatVector::GetData<int64_t>(chunk->data[0]);
            for (duckdb::idx_t i = 0; i < chunk->size(); ++i)
                checksum += static_cast<uint64_t>(values[i]) + 1;
        }
        if (result->HasError()) throw std::runtime_error(result->GetError());
        if (source_->seeks - before != count) throw std::runtime_error("incorrect DuckDB batch seek count");
        return checksum;
    }

    uint64_t read(const std::vector<Query>& queries) override {
        const auto seeks_before = source_->seeks;
        uint64_t checksum = 0;
        for (const Query& q : queries) {
            auto result = point_->Execute(q.a);
            if (result->HasError()) throw std::runtime_error(result->GetError());
            while (auto chunk = result->Fetch()) {
                auto values = duckdb::FlatVector::GetData<int64_t>(chunk->data[0]);
                for (duckdb::idx_t i = 0; i < chunk->size(); ++i)
                    checksum += static_cast<uint64_t>(values[i]) + 1;
            }
            if (result->HasError()) throw std::runtime_error(result->GetError());
        }
        if (source_->seeks - seeks_before != queries.size())
            throw std::runtime_error("DuckDB did not seek once per point query in reuse study");
        return checksum;
    }

private:
    static duckdb::DBConfig* single_thread(duckdb::DBConfig& config) {
        config.options.maximum_threads = 1;
        return &config;
    }
    duckdb::DBConfig config_;
    duckdb::DuckDB db_;
    duckdb::Connection connection_;
    duckdb::shared_ptr<ScanSource> source_;
    duckdb::unique_ptr<duckdb::PreparedStatement> point_;
};

} // namespace

std::unique_ptr<Session> open_session(const Dataset& data, const study::Candidate& candidate, bool batch) {
    return std::make_unique<DuckSession>(data, candidate, batch);
}

std::string engine_version() {
    const std::string version = duckdb::DuckDB::LibraryVersion();
    if (version != "v1.4.3") throw std::runtime_error("expected DuckDB v1.4.3, got " + version);
    return "DuckDB " + version;
}

} // namespace reuse
