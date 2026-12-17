#pragma once

#include "way_trace.hpp"
#include "workload.hpp"

#include <chrono>
#include <functional>
#include <optional>
#include <ostream>

namespace study {
namespace fs = std::filesystem;
using Clock = std::chrono::steady_clock;
inline uint64_t ns_since(Clock::time_point start) {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - start).count();
}

enum class CandidateSet { Default, Shared, Reference };

struct Options {
    std::string mode, source = "skew";
    fs::path output;
    size_t n = 100'000, repeats = 5, seed = 560;
    fs::path ways;
    std::string trace_order = "way";
    size_t calibration_queries = 20'000, queries = 100'000, budget_bytes = 65'536, sparse_stride = 256;
    CandidateSet candidate_set = CandidateSet::Default;
    std::pair<size_t, size_t> calibration_session{20'000, 256};
    std::vector<std::pair<size_t, size_t>> sessions;
};

Options options(int argc, char** argv, fs::path default_output = "results/study");
std::shared_ptr<Dataset> dataset(const Options& o);
std::string csv_field(const std::string& value);

struct Candidate {
    std::string strategy;
    size_t parameter;
};

struct CostQueries {
    const std::vector<Query>& points;
    const std::vector<Query>& ranges;
    const std::vector<Query>& mixed;
    bool calibration;
};

struct CostTiming {
    std::string name;
    std::optional<size_t> bytes;
    uint64_t build_ns = 0, setup_ns = 0, point_ns = 0, range_ns = 0, total_ns = 0, checksum = 0;
#ifdef PGM_PROFILE_SEEKS
    uint64_t seek_calls = 0, seek_ns = 0;
#endif
};

// Start after opening the engine and loading the common data. Setup includes the index and prepared SQL.
template<class Read>
void time_reads(CostTiming& timing, Clock::time_point start, const CostQueries& queries, Read read) {
    const auto ready = Clock::now();
    timing.setup_ns = std::chrono::duration_cast<std::chrono::nanoseconds>(ready - start).count();
    if (queries.calibration) {
        timing.checksum = read(queries.points);
        timing.point_ns = ns_since(ready);
        const auto range_start = Clock::now();
        timing.checksum += read(queries.ranges);
        timing.range_ns = ns_since(range_start);
    } else {
        timing.checksum = read(queries.mixed);
    }
    timing.total_ns = ns_since(start);
}

using MeasureCost = std::function<CostTiming(const Candidate&, const CostQueries&)>;
void run_cost(const Options& o, const Dataset& ds, std::ostream& out, const MeasureCost& measure,
              const std::vector<Candidate>& references = {});

struct TraceTiming {
    std::string name;
    size_t bytes = 0;
    uint64_t setup_ns = 0, read_ns = 0;
    uint64_t total() const { return setup_ns + read_ns; }
};

using MeasureTrace = std::function<TraceTiming(const Candidate&, const WaySample&, size_t)>;
void run_trace(const Options& o, const Dataset& ds, std::ostream& out, const MeasureTrace& time_trace);
void write_results(const fs::path& file, const std::function<void(std::ostream&)>& write);
} // namespace study
