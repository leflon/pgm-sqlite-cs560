#include "scan.hpp"
#include "radix_binary.hpp"

#include <limits>
#include <numeric>

ScanSource::ScanSource(const Dataset& data, const study::Candidate& candidate) : data(data) {
    replace_index(candidate);
}

void ScanSource::replace_index(const study::Candidate& candidate) {
    index.reset();
    if (candidate.strategy == "binary")
        index = std::make_unique<BinarySearchStrategy>(data.keys.data(), data.size());
    else if (candidate.strategy == "rbs")
        index = std::make_unique<radix::CompactRBS>(data.keys.data(), data.size(), radix::compact_bytes(candidate.parameter));
    else if (candidate.strategy == "sparse")
        index = std::make_unique<SparseIndexStrategy>(data.keys.data(), data.size(), candidate.parameter);
    else if (candidate.strategy == "btree")
        index = std::make_unique<BTreeStrategy>(data.keys.data(), data.size());
    else if (candidate.strategy == "pgm")
        index = create_pgm_strategy(candidate.parameter, data.keys.data(), data.size());
    else
        throw std::invalid_argument("unknown scan strategy: " + candidate.strategy);
}

namespace {
using namespace duckdb;

struct Binding : FunctionData {
    explicit Binding(shared_ptr<ScanSource> source) : source(std::move(source)) {}
    shared_ptr<ScanSource> source;
    unique_ptr<FunctionData> Copy() const override { return make_uniq<Binding>(source); }
    bool Equals(const FunctionData& other) const override { return other.Cast<Binding>().source == source; }
};

unique_ptr<FunctionData> bind(ClientContext&, TableFunctionBindInput& input,
                              vector<LogicalType>& types, vector<string>& names) {
    auto source = shared_ptr_cast<TableFunctionInfo, ScanSource>(input.table_function.function_info);
    names = {"key", "val"};
    types = {LogicalType::BIGINT, LogicalType::BIGINT};
    if (source->data.is_osm) {
        names.insert(names.end(), {"lat", "lon"});
        types.insert(types.end(), {LogicalType::DOUBLE, LogicalType::DOUBLE});
    }
    return make_uniq<Binding>(std::move(source));
}

struct Cursor : GlobalTableFunctionState {
    vector<column_t> output_columns;
    size_t pos = 0;
    int64_t low = std::numeric_limits<int64_t>::min();
    int64_t high = std::numeric_limits<int64_t>::max();
    bool has_lower = false, empty = false;

    void apply(const TableFilter& filter) {
        switch (filter.filter_type) {
        case TableFilterType::CONJUNCTION_AND:
            for (const auto& child : filter.Cast<ConjunctionAndFilter>().child_filters) apply(*child);
            return;
        case TableFilterType::IS_NOT_NULL:
        case TableFilterType::OPTIONAL_FILTER:
            return;
        case TableFilterType::IS_NULL:
            empty = true;
            return;
        case TableFilterType::CONSTANT_COMPARISON:
            break;
        default:
            throw NotImplementedException("pgm_scan supports conjunctive BIGINT key bounds");
        }
        const auto& comparison = filter.Cast<ConstantFilter>();
        if (comparison.constant.IsNull()) {
            empty = true;
            return;
        }
        const int64_t key = comparison.constant.GetValue<int64_t>();
        switch (comparison.comparison_type) {
        case ExpressionType::COMPARE_EQUAL:
            low = std::max(low, key);
            high = std::min(high, key);
            has_lower = true;
            break;
        case ExpressionType::COMPARE_GREATERTHANOREQUALTO:
            low = std::max(low, key);
            has_lower = true;
            break;
        case ExpressionType::COMPARE_GREATERTHAN:
            if (key == std::numeric_limits<int64_t>::max()) empty = true;
            else low = std::max(low, key + 1);
            has_lower = true;
            break;
        case ExpressionType::COMPARE_LESSTHANOREQUALTO:
            high = std::min(high, key);
            break;
        case ExpressionType::COMPARE_LESSTHAN:
            if (key == std::numeric_limits<int64_t>::min()) empty = true;
            else high = std::min(high, key - 1);
            break;
        default:
            throw NotImplementedException("pgm_scan supports equality and ordered key comparisons");
        }
    }
};

unique_ptr<GlobalTableFunctionState> init(ClientContext&, TableFunctionInitInput& input) {
    auto& source = *input.bind_data->Cast<Binding>().source;
    auto cursor = make_uniq<Cursor>();
    if (input.filters) {
        for (const auto& entry : input.filters->filters) {
            if (input.column_ids.at(entry.first) != 0) throw InternalException("unexpected non-key filter");
            cursor->apply(*entry.second);
        }
    }
    // Filter and projection IDs both index the scan columns. Only projected columns leave the scan.
    if (input.projection_ids.empty()) {
        cursor->output_columns = std::move(input.column_ids);
    } else {
        cursor->output_columns.reserve(input.projection_ids.size());
        for (auto projection : input.projection_ids)
            cursor->output_columns.push_back(input.column_ids.at(projection));
    }
    if (cursor->empty || cursor->low > cursor->high) cursor->pos = source.data.size();
    else if (cursor->has_lower) {
        cursor->pos = source.index->seek_lower_bound(cursor->low);
        ++source.seeks;
    }
    return std::move(cursor);
}

void scan(ClientContext&, TableFunctionInput& input, DataChunk& out) {
    const auto& data = input.bind_data->Cast<Binding>().source->data;
    auto& cursor = input.global_state->Cast<Cursor>();
    const size_t first = cursor.pos;
    const size_t limit = first + std::min<size_t>(STANDARD_VECTOR_SIZE, data.size() - first);
    while (cursor.pos < limit && data.keys[cursor.pos] <= cursor.high) ++cursor.pos;
    const size_t count = cursor.pos - first;
    out.SetCardinality(count);
    if (!count) return;
    for (idx_t col = 0; col < cursor.output_columns.size(); ++col) {
        const auto id = cursor.output_columns[col];
        auto& vec = out.data[col];
        if (id == 0)
            std::copy_n(data.keys.data() + first, count, FlatVector::GetData<int64_t>(vec));
        else if (id == 1 && !data.is_osm)
            std::copy_n(data.values.data() + first, count, FlatVector::GetData<int64_t>(vec));
        else if (id == 1 || id == COLUMN_IDENTIFIER_ROW_ID)
            std::iota(FlatVector::GetData<int64_t>(vec), FlatVector::GetData<int64_t>(vec) + count, int64_t(first));
        else
            std::copy_n((id == 2 ? data.lats : data.lons).data() + first, count, FlatVector::GetData<double>(vec));
    }
}
} // namespace

void register_scan(duckdb::Connection& connection, const duckdb::shared_ptr<ScanSource>& source) {
    duckdb::TableFunction function("pgm_scan", {}, scan, bind, init);
    function.function_info = source;
    function.projection_pushdown = true;
    function.filter_pushdown = true;
    function.filter_prune = true;
    function.supports_pushdown_type = [](const duckdb::FunctionData&, duckdb::idx_t col) { return col == 0; };
    // Destroy via the SDK's virtual base destructor, including when linking the Windows DLL.
    std::unique_ptr<duckdb::CreateFunctionInfo> info(new duckdb::CreateTableFunctionInfo(std::move(function)));
    connection.context->RegisterFunction(*info);
}
