#pragma once

#include <cstddef>
#include <cstdint>
#include <memory>
#include <string>
#include <vector>

struct Dataset {
    std::string name;
    std::vector<int64_t> keys;
    std::vector<int64_t> values;
    // Optional extra columns for OSM nodes (lat, lon)
    std::vector<double> lats;
    std::vector<double> lons;
    bool is_osm = false;

    size_t size() const { return keys.size(); }
    size_t raw_data_bytes() const {
        if (is_osm) {
            return keys.size() * (sizeof(int64_t) + 2 * sizeof(double));
        }
        return keys.size() * (sizeof(int64_t) + sizeof(int64_t));
    }

    // Load SOSD binary format: 8-byte uint64 count followed by uint64 keys.
    // By default filter out keys >= INT64_MAX (including the FB tail sentinels).
    // Centering translates each unsigned key by -2^63 without changing gaps.
    // UINT64_MAX would become the reserved PGM sentinel and is rejected.
    static std::shared_ptr<Dataset> load_sosd_binary(const std::string& path, size_t max_keys = 0,
                                                     bool spread_across_domain = false,
                                                     bool center_unsigned = false);

    // Generate or load SOSD uniform_dense dataset: key[i] = i + 42 (exact gen_uniform.py formula)
    static std::shared_ptr<Dataset> make_uniform_dense(size_t num_keys, int64_t offset = 42);

    // Load extracted OSM nodes binary file (count + N * {int64 node_id, double lat, double lon})
    static std::shared_ptr<Dataset> load_osm_binary(const std::string& path, size_t max_keys = 0);
};

class DatasetRegistry {
public:
    static void register_dataset(const std::string& id, std::shared_ptr<const Dataset> ds);
    static std::shared_ptr<const Dataset> get_dataset(const std::string& id);
    static void clear();
};
