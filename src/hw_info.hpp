#pragma once

#include <cstdint>
#include <string>

struct HardwareInfo {
    std::string os_name;
    std::string os_release;
    std::string arch;
    std::string cpu_brand;
    int physical_cores = 1;
    int logical_cores = 1;
    uint64_t l1d_cache_bytes = 0;
    uint64_t l2_cache_bytes = 0;
    uint64_t l3_cache_bytes = 0;
    uint64_t effective_llc_bytes = 0;
    std::string llc_description;
    uint64_t ram_bytes = 0;
    std::string sqlite_version;
    int sqlite_version_number = 0;
    bool linux_perf_available = false;
    std::string perf_notes;

    static HardwareInfo detect();
    std::string to_json() const;
    std::string to_summary_string() const;
};
