#include "bridge.h"
#include "reuse_study.hpp"
#include "strategies.hpp"
#include "radix_binary.hpp"

#include <cstdio>
#include <type_traits>

namespace {
// A PostgreSQL backend runs a single query at a time. The SPI statement calls
// the SQL function below only while its driver's session is alive.
const Dataset* active_data = nullptr;
const SearchStrategy* active_index = nullptr;

std::unique_ptr<SearchStrategy> build(const Dataset& data, const study::Candidate& candidate) {
    const auto* keys = data.keys.data();
    if (candidate.strategy == "binary") return std::make_unique<BinarySearchStrategy>(keys, data.size());
    if (candidate.strategy == "rbs")
        return std::make_unique<radix::CompactRBS>(keys, data.size(), radix::compact_bytes(candidate.parameter));
    if (candidate.strategy == "pgm" && candidate.parameter == 64)
        return std::make_unique<PGMStrategy<64>>(keys, data.size());
    if (candidate.strategy == "sparse") return std::make_unique<SparseIndexStrategy>(keys, data.size(), candidate.parameter);
    throw std::invalid_argument("unsupported PostgreSQL search strategy: " + candidate.strategy);
}

class PostgresSession final : public reuse::Session {
public:
    PostgresSession(const Dataset& data, const study::Candidate& candidate, bool batch) : index_(build(data, candidate)) {
        if (active_index) throw std::logic_error("nested PostgreSQL benchmark session");
        char error[PGM_ERROR_LEN]{};
        plan_ = pgm_spi_open(batch, error);
        if (!plan_) throw std::runtime_error(error);
        active_data = &data;
        active_index = index_.get();
    }
    ~PostgresSession() override {
        active_index = nullptr;
        active_data = nullptr;
        pgm_spi_close();
    }
    size_t index_bytes() const override { return index_->index_size_bytes(); }
    void replace_index(const study::Candidate& candidate) override {
        active_index = nullptr;
        index_.reset();
        index_ = build(*active_data, candidate);
        active_index = index_.get();
    }
    uint64_t read(const std::vector<Query>& queries) override {
        static_assert(std::is_standard_layout_v<Query> && offsetof(Query, a) == 0);
        char error[PGM_ERROR_LEN]{};
        uint64_t checksum = 0;
        if (!pgm_spi_read(plan_, queries.data(), queries.size(), sizeof(Query), 0, &checksum, error))
            throw std::runtime_error(error);
        return checksum;
    }
    uint64_t read_batch(const int64_t* keys, size_t count) override {
        char error[PGM_ERROR_LEN]{};
        uint64_t checksum = 0;
        if (!pgm_spi_read(plan_, keys, count, sizeof(*keys), 1, &checksum, error))
            throw std::runtime_error(error);
        return checksum;
    }
private:
    std::unique_ptr<SearchStrategy> index_;
    void* plan_ = nullptr;
};
} // namespace

extern "C" int pgm_lookup_values(int64_t key, const int64_t** values, size_t* count) {
    if (!active_index) return 0;
    const auto first = active_index->seek_lower_bound(key);
    size_t end = first;
    while (end < active_data->size() && active_data->keys[end] == key) ++end;
    *values = active_data->values.data() + first;
    *count = end - first;
    return 1;
}

namespace reuse {
std::unique_ptr<Session> open_session(const Dataset& data, const study::Candidate& candidate, bool batch) {
    return std::make_unique<PostgresSession>(data, candidate, batch);
}
std::string engine_version() { return std::string("PostgreSQL ") + pgm_server_version(); }
} // namespace reuse

extern "C" int pgm_run_driver(int argc, char** argv, const char* directory, char* error) {
    try {
        reuse::run_cli(argc, argv, directory);
        DatasetRegistry::clear();
        return 1;
    } catch (const std::exception& ex) {
        std::snprintf(error, PGM_ERROR_LEN, "%s", ex.what());
    } catch (...) {
        std::snprintf(error, PGM_ERROR_LEN, "unknown PostgreSQL benchmark error");
    }
    DatasetRegistry::clear();
    return 0;
}
