#include "dataset.hpp"

#include <algorithm>
#include <fstream>
#include <limits>
#include <mutex>
#include <stdexcept>
#include <unordered_map>

namespace {
std::mutex g_registry_mutex;
std::unordered_map<std::string, std::shared_ptr<const Dataset>> g_registry;

#pragma pack(push, 1)
struct OsmNodeRecord {
    int64_t node_id;
    double lat;
    double lon;
};
#pragma pack(pop)
} // namespace

std::shared_ptr<Dataset> Dataset::load_sosd_binary(const std::string& path, size_t max_keys,
                                                   bool spread_across_domain, bool center_unsigned) {
    std::ifstream in(path, std::ios::binary);
    if (!in.is_open()) {
        throw std::runtime_error("Cannot open SOSD binary file: " + path);
    }
    uint64_t total_count = 0;
    in.read(reinterpret_cast<char*>(&total_count), sizeof(total_count));
    if (!in) {
        throw std::runtime_error("Failed to read count header from: " + path);
    }

    auto ds = std::make_shared<Dataset>();
    ds->name = path;
    const bool spread = spread_across_domain && max_keys > 0 && max_keys < total_count;
    const size_t to_read = spread ? max_keys : (max_keys > 0 && max_keys < total_count ? max_keys : total_count);
    ds->keys.reserve(to_read);

    // For size sweeps, retain evenly spaced ranks across the whole SOSD file rather than
    // measuring only a prefix. Read sequentially in bounded chunks to avoid a second
    // full-dataset allocation.
    constexpr size_t kChunkKeys = 1U << 20;
    std::vector<uint64_t> chunk(kChunkKeys);
    uint64_t source_idx = 0;
    const uint64_t stride = spread ? (total_count + to_read - 1) / to_read : 1;
    while (source_idx < (spread ? total_count : to_read)) {
        const size_t count = static_cast<size_t>(std::min<uint64_t>(
            kChunkKeys, (spread ? total_count : to_read) - source_idx));
        in.read(reinterpret_cast<char*>(chunk.data()), static_cast<std::streamsize>(count * sizeof(uint64_t)));
        if (!in) {
            throw std::runtime_error("Failed to read key payload from: " + path);
        }
        for (size_t j = 0; j < count; ++j) {
            const uint64_t source_position = source_idx + j;
            if (!spread || (source_position % stride == 0 && ds->keys.size() < to_read)) {
                const uint64_t key = chunk[j];
                if (center_unsigned) {
                    if (key == std::numeric_limits<uint64_t>::max())
                        throw std::runtime_error("UINT64_MAX maps to the PGM sentinel");
                    constexpr auto midpoint = uint64_t{1} << 63;
                    ds->keys.push_back(key >= midpoint ? static_cast<int64_t>(key - midpoint)
                        : std::numeric_limits<int64_t>::min() + static_cast<int64_t>(key));
                } else if (key < static_cast<uint64_t>(std::numeric_limits<int64_t>::max())) {
                    ds->keys.push_back(static_cast<int64_t>(key));
                }
            }
        }
        source_idx += count;
    }

    if (!std::is_sorted(ds->keys.begin(), ds->keys.end())) {
        std::sort(ds->keys.begin(), ds->keys.end());
    }

    ds->values.resize(ds->keys.size());
    for (size_t i = 0; i < ds->values.size(); ++i) {
        ds->values[i] = static_cast<int64_t>(i) * 10 + 1;
    }
    return ds;
}

std::shared_ptr<Dataset> Dataset::make_uniform_dense(size_t num_keys, int64_t offset) {
    auto ds = std::make_shared<Dataset>();
    ds->name = "uniform_dense_" + std::to_string(num_keys);
    ds->keys.resize(num_keys);
    ds->values.resize(num_keys);
    for (size_t i = 0; i < num_keys; ++i) {
        ds->keys[i] = static_cast<int64_t>(i) + offset;
        ds->values[i] = static_cast<int64_t>(i) * 10 + 1;
    }
    return ds;
}

std::shared_ptr<Dataset> Dataset::load_osm_binary(const std::string& path, size_t max_keys) {
    std::ifstream in(path, std::ios::binary);
    if (!in.is_open()) {
        throw std::runtime_error("Cannot open OSM binary file: " + path);
    }
    uint64_t total_count = 0;
    in.read(reinterpret_cast<char*>(&total_count), sizeof(total_count));
    if (!in) {
        throw std::runtime_error("Failed to read count header from OSM file: " + path);
    }

    size_t to_read = total_count;
    if (max_keys > 0 && max_keys < to_read) {
        to_read = max_keys;
    }

    std::vector<OsmNodeRecord> raw(to_read);
    in.read(reinterpret_cast<char*>(raw.data()), static_cast<std::streamsize>(to_read * sizeof(OsmNodeRecord)));
    if (!in) {
        throw std::runtime_error("Failed to read OSM node records from: " + path);
    }

    auto ds = std::make_shared<Dataset>();
    ds->name = path;
    ds->is_osm = true;
    ds->keys.resize(to_read);
    ds->lats.resize(to_read);
    ds->lons.resize(to_read);

    for (size_t i = 0; i < to_read; ++i) {
        ds->keys[i] = raw[i].node_id;
        ds->lats[i] = raw[i].lat;
        ds->lons[i] = raw[i].lon;
    }
    return ds;
}

void DatasetRegistry::register_dataset(const std::string& id, std::shared_ptr<const Dataset> ds) {
    std::lock_guard<std::mutex> lock(g_registry_mutex);
    g_registry[id] = std::move(ds);
}

std::shared_ptr<const Dataset> DatasetRegistry::get_dataset(const std::string& id) {
    std::lock_guard<std::mutex> lock(g_registry_mutex);
    auto it = g_registry.find(id);
    if (it == g_registry.end()) {
        return nullptr;
    }
    return it->second;
}

void DatasetRegistry::clear() {
    std::lock_guard<std::mutex> lock(g_registry_mutex);
    g_registry.clear();
}
