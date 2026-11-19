#include "hw_info.hpp"
#include "sqlite3.h"

#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <set>
#include <sstream>
#include <sys/utsname.h>
#include <unistd.h>

#if defined(__APPLE__)
#include <sys/sysctl.h>
#endif

namespace {

#if defined(__APPLE__)
uint64_t sysctl_u64(const char* name) {
    uint64_t val = 0;
    size_t len = sizeof(val);
    if (sysctlbyname(name, &val, &len, nullptr, 0) == 0) {
        if (len == 4) {
            uint32_t v32 = 0;
            std::memcpy(&v32, &val, sizeof(v32));
            return v32;
        }
        return val;
    }
    return 0;
}

std::string sysctl_str(const char* name) {
    size_t len = 0;
    if (sysctlbyname(name, nullptr, &len, nullptr, 0) != 0 || len == 0) {
        return "";
    }
    std::string s(len, '\0');
    if (sysctlbyname(name, s.data(), &len, nullptr, 0) != 0) {
        return "";
    }
    while (!s.empty() && (s.back() == '\0' || s.back() == '\n')) {
        s.pop_back();
    }
    return s;
}
#endif

uint64_t parse_linux_cache_size(const std::string& path) {
    std::ifstream f(path);
    if (!f.is_open()) return 0;
    std::string s;
    std::getline(f, s);
    if (s.empty()) return 0;
    char* end = nullptr;
    uint64_t v = std::strtoull(s.c_str(), &end, 10);
    if (end && (*end == 'K' || *end == 'k')) v *= 1024ULL;
    else if (end && (*end == 'M' || *end == 'm')) v *= 1024ULL * 1024ULL;
    return v;
}

} // namespace

HardwareInfo HardwareInfo::detect() {
    HardwareInfo info;

    struct utsname uts{};
    if (uname(&uts) == 0) {
        info.os_name = uts.sysname;
        info.os_release = uts.release;
        info.arch = uts.machine;
    }

    info.sqlite_version = sqlite3_libversion();
    info.sqlite_version_number = sqlite3_libversion_number();

    long nprocs = sysconf(_SC_NPROCESSORS_ONLN);
    if (nprocs > 0) {
        info.logical_cores = static_cast<int>(nprocs);
        info.physical_cores = static_cast<int>(nprocs);
    }

#if defined(__APPLE__)
    info.cpu_brand = sysctl_str("machdep.cpu.brand_string");
    uint64_t pcpu = sysctl_u64("hw.physicalcpu");
    uint64_t lcpu = sysctl_u64("hw.logicalcpu");
    if (pcpu > 0) info.physical_cores = static_cast<int>(pcpu);
    if (lcpu > 0) info.logical_cores = static_cast<int>(lcpu);
    info.ram_bytes = sysctl_u64("hw.memsize");

    // Check performance cluster caches first (Apple Silicon heterogeneous cores)
    uint64_t p_l1d = sysctl_u64("hw.perflevel0.l1dcachesize");
    uint64_t p_l2  = sysctl_u64("hw.perflevel0.l2cachesize");
    uint64_t e_l2  = sysctl_u64("hw.perflevel1.l2cachesize");
    uint64_t l3    = sysctl_u64("hw.l3cachesize");

    info.l1d_cache_bytes = p_l1d ? p_l1d : sysctl_u64("hw.l1dcachesize");
    info.l2_cache_bytes  = p_l2 ? p_l2 : sysctl_u64("hw.l2cachesize");
    info.l3_cache_bytes  = l3;

    if (l3 > 0) {
        info.effective_llc_bytes = l3;
        info.llc_description = "Dedicated L3 cache (hw.l3cachesize)";
    } else if (p_l2 > 0) {
        info.effective_llc_bytes = p_l2;
        std::ostringstream oss;
        oss << "Apple Silicon P-cluster shared L2 LLC (" << (p_l2 / (1024 * 1024))
            << " MiB P-cluster, " << (e_l2 / (1024 * 1024)) << " MiB E-cluster; no separate CPU L3 sysctl)";
        info.llc_description = oss.str();
    } else {
        info.effective_llc_bytes = info.l2_cache_bytes;
        info.llc_description = "L2 cache (hw.l2cachesize)";
    }

    info.linux_perf_available = false;
    info.perf_notes = "Host OS is Darwin/macOS (" + info.arch + "); Linux perf_events (perf stat LLC-load-misses) is not supported by the XNU kernel.";
#else
    // Linux runtime detection via /proc and /sys
    {
        std::ifstream cpuinfo("/proc/cpuinfo");
        std::string line;
        int physical_id = -1;
        int core_id = -1;
        std::set<std::pair<int, int>> unique_cores;
        auto record_core = [&]() {
            if (physical_id >= 0 && core_id >= 0) unique_cores.emplace(physical_id, core_id);
            physical_id = -1;
            core_id = -1;
        };
        while (std::getline(cpuinfo, line)) {
            auto pos = line.find(':');
            if (pos == std::string::npos) {
                if (line.empty()) record_core();
                continue;
            }
            const std::string key = line.substr(0, pos);
            const std::string value = line.substr(pos + 1);
            if (key.find("model name") != std::string::npos && info.cpu_brand.empty()) {
                const auto first = value.find_first_not_of(" \t");
                if (first != std::string::npos) info.cpu_brand = value.substr(first);
            } else if (key.find("physical id") != std::string::npos) {
                physical_id = std::atoi(value.c_str());
            } else if (key.find("core id") != std::string::npos) {
                core_id = std::atoi(value.c_str());
            }
        }
        record_core();
        if (!unique_cores.empty()) info.physical_cores = static_cast<int>(unique_cores.size());
    }
    {
        std::ifstream meminfo("/proc/meminfo");
        std::string key;
        uint64_t val_kb = 0;
        std::string unit;
        while (meminfo >> key >> val_kb >> unit) {
            if (key == "MemTotal:") {
                info.ram_bytes = val_kb * 1024ULL;
                break;
            }
        }
    }
    const std::filesystem::path cache_dir("/sys/devices/system/cpu/cpu0/cache");
    if (std::filesystem::exists(cache_dir)) {
        for (const auto& entry : std::filesystem::directory_iterator(cache_dir)) {
            const auto index_name = entry.path().filename().string();
            if (index_name.rfind("index", 0) != 0) continue;
            std::ifstream level_file(entry.path() / "level");
            std::ifstream type_file(entry.path() / "type");
            int level = 0;
            std::string type;
            level_file >> level;
            type_file >> type;
            const uint64_t bytes = parse_linux_cache_size((entry.path() / "size").string());
            if (bytes == 0 || (type != "Data" && type != "Unified")) continue;
            if (level == 1) info.l1d_cache_bytes = std::max(info.l1d_cache_bytes, bytes);
            else if (level == 2) info.l2_cache_bytes = std::max(info.l2_cache_bytes, bytes);
            else if (level == 3) info.l3_cache_bytes = std::max(info.l3_cache_bytes, bytes);
        }
    }
    if (info.l3_cache_bytes > 0) {
        info.effective_llc_bytes = info.l3_cache_bytes;
        info.llc_description = "Linux sysfs highest detected L3 cache for cpu0";
    } else {
        info.effective_llc_bytes = info.l2_cache_bytes;
        info.llc_description = "Linux sysfs highest detected L2 cache for cpu0 (no L3 found)";
    }

    int rc = std::system("perf stat -e cache-misses true >/dev/null 2>&1");
    info.linux_perf_available = (rc == 0);
    info.perf_notes = info.linux_perf_available
        ? "Linux perf_events available and permitted"
        : "Linux perf binary missing or perf_event_paranoid restricts hardware counter access";
#endif

    if (info.cpu_brand.empty()) {
        info.cpu_brand = info.arch;
    }
    return info;
}

std::string HardwareInfo::to_json() const {
    std::ostringstream oss;
    oss << "{\n"
        << "  \"os_name\": \"" << os_name << "\",\n"
        << "  \"os_release\": \"" << os_release << "\",\n"
        << "  \"arch\": \"" << arch << "\",\n"
        << "  \"cpu_brand\": \"" << cpu_brand << "\",\n"
        << "  \"physical_cores\": " << physical_cores << ",\n"
        << "  \"logical_cores\": " << logical_cores << ",\n"
        << "  \"l1d_cache_bytes\": " << l1d_cache_bytes << ",\n"
        << "  \"l2_cache_bytes\": " << l2_cache_bytes << ",\n"
        << "  \"l3_cache_bytes\": " << l3_cache_bytes << ",\n"
        << "  \"effective_llc_bytes\": " << effective_llc_bytes << ",\n"
        << "  \"effective_llc_mib\": " << (static_cast<double>(effective_llc_bytes) / (1024.0 * 1024.0)) << ",\n"
        << "  \"llc_description\": \"" << llc_description << "\",\n"
        << "  \"ram_bytes\": " << ram_bytes << ",\n"
        << "  \"ram_gib\": " << (static_cast<double>(ram_bytes) / (1024.0 * 1024.0 * 1024.0)) << ",\n"
        << "  \"sqlite_version\": \"" << sqlite_version << "\",\n"
        << "  \"sqlite_version_number\": " << sqlite_version_number << ",\n"
        << "  \"linux_perf_available\": " << (linux_perf_available ? "true" : "false") << ",\n"
        << "  \"perf_notes\": \"" << perf_notes << "\"\n"
        << "}\n";
    return oss.str();
}

std::string HardwareInfo::to_summary_string() const {
    std::ostringstream oss;
    oss << "CPU: " << cpu_brand << " (" << physical_cores << " physical / " << logical_cores << " logical cores) | "
        << "LLC: " << (effective_llc_bytes / (1024 * 1024)) << " MiB (" << llc_description << ") | "
        << "RAM: " << (ram_bytes / (1024 * 1024 * 1024)) << " GiB | "
        << "OS: " << os_name << " " << os_release << " (" << arch << ") | "
        << "SQLite: " << sqlite_version;
    return oss.str();
}
