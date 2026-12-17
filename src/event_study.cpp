#include "event_study.hpp"
#include "strategies.hpp"

#include <algorithm>
#include <array>
#include <chrono>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <numeric>
#include <random>

namespace fs = std::filesystem;
namespace eventstudy {
namespace {
using Clock = std::chrono::steady_clock;
constexpr int hours = 96, groups = 128;
constexpr int64_t hour_ms = 3'600'000;
const std::array<std::string, 3> regimes{"quiet", "normal", "burst"};

int64_t elapsed(Clock::time_point start) {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now() - start).count();
}

struct Options {
    size_t n = 1'000'000;
    uint64_t seed = 560;
    unsigned repeats = 5, per_regime = 8;
    std::string layout = "chronological";
    fs::path output;
};

Options parse(int argc, char** argv) {
    Options o;
    for (int i = 1; i < argc; ++i) {
        const std::string flag = argv[i];
        if (++i == argc) throw std::invalid_argument("missing value for " + flag);
        const std::string value = argv[i];
        if (flag == "--output-dir") { o.output = value; continue; }
        if (flag == "--layout" && (value == "chronological" || value == "shuffled")) {
            o.layout = value;
            continue;
        }
        if (value.empty() || value.find_first_not_of("0123456789") != std::string::npos)
            throw std::invalid_argument("expected an unsigned integer for " + flag);
        const auto v = std::stoull(value);
        if (flag == "--seed") o.seed = v;
        else if (flag == "--rows" && v >= hours && v <= 1'000'000'000) o.n = static_cast<size_t>(v);
        else if (flag == "--repeats" && v > 0 && v <= 10000) o.repeats = static_cast<unsigned>(v);
        else if (flag == "--windows-per-regime" && v > 0 && v <= hours / 3)
            o.per_regime = static_cast<unsigned>(v);
        else throw std::invalid_argument("unknown option or out-of-range value: " + flag);
    }
    if (o.output.empty()) throw std::invalid_argument("--output-dir must be a fresh result directory");
    return o;
}

struct Snapshot {
    std::vector<Event> events;
    std::vector<int64_t> times;
    std::array<int64_t, groups> frequencies{};
    std::array<int, hours> regime{};
    std::array<size_t, hours + 1> offsets{};
    uint64_t fingerprint = 14695981039346656037ULL;
};

Snapshot generate(const Options& o) {
    Snapshot s;
    std::mt19937_64 data(o.seed);
    for (int h = 0; h < hours; ++h) s.regime[h] = h % 3;
    std::shuffle(s.regime.begin(), s.regime.end(), data);
    const std::array<int, 3> low{1, 12, 52}, high{4, 30, 104};
    std::array<uint64_t, hours + 1> weight{};
    for (int h = 0; h < hours; ++h) {
        const auto r = s.regime[h];
        weight[h+1] = weight[h] + std::uniform_int_distribution<>(low[r], high[r])(data);
    }
    s.events.reserve(o.n);
    s.times.reserve(o.n);
    std::uniform_int_distribution<int64_t> tick(0, hour_ms - 1), device(0, groups - 1), error(0, 15);
    for (int h = 0; h < hours; ++h) {
        s.offsets[h+1] = weight[h+1] * o.n / weight.back();
        for (size_t i = s.offsets[h]; i < s.offsets[h+1]; ++i)
            s.times.push_back(h * hour_ms + tick(data));
        std::sort(s.times.begin() + s.offsets[h], s.times.end());
        for (size_t i = s.offsets[h]; i < s.offsets[h+1]; ++i) {
            Event e{s.times[i], device(data), error(data) == 0, static_cast<int64_t>(i + 1)};
            ++s.frequencies[e.device];
            s.events.push_back(e);
            for (auto v : {e.ts, e.device, e.error, e.id})
                s.fingerprint = (s.fingerprint ^ static_cast<uint64_t>(v)) * 1099511628211ULL;
        }
    }
    return s;
}

struct Query {
    int hour;
    Window w;
    int64_t time_rows, device_rows, matched = 0, checksum = 0;
};

std::vector<Query> queries(const Snapshot& s, const Options& o) {
    std::mt19937_64 rng(o.seed ^ 0xc6bc279692b5cc83ULL);
    std::vector<Query> out;
    for (int r = 0; r < 3; ++r) {
        std::vector<int> choices;
        for (int h = 0; h < hours; ++h) if (s.regime[h] == r) choices.push_back(h);
        std::shuffle(choices.begin(), choices.end(), rng);
        for (unsigned i = 0; i < o.per_regime; ++i) {
            const int h = choices[i];
            const int64_t d = std::uniform_int_distribution<int64_t>(0, groups - 1)(rng);
            Query q{h, {h * hour_ms, (h + 1) * hour_ms, d},
                    static_cast<int64_t>(s.offsets[h+1] - s.offsets[h]), s.frequencies[d]};
            for (size_t j = s.offsets[h]; j < s.offsets[h+1]; ++j) {
                const auto& e = s.events[j];
                if (e.device == d && e.error) { ++q.matched; q.checksum += e.id; }
            }
            out.push_back(q);
        }
    }
    return out;
}

// Interpolate rank between equally spaced order statistics. Only sample keys are stored.
class Histogram {
    std::vector<int64_t> samples;
    size_t n;
    size_t rank_at(size_t i) const { return i * (n - 1) / (samples.size() - 1); }
public:
    Histogram(const std::vector<int64_t>& keys, size_t budget) : n(keys.size()) {
        size_t count = std::min(n, budget / sizeof(int64_t));
        if (count < 2) throw std::invalid_argument("insufficient histogram budget");
        samples.resize(count);
        for (size_t i = 0; i < count; ++i) samples[i] = keys[rank_at(i)];
    }
    size_t rank(int64_t key) const {
        if (key <= samples.front()) return 0;
        if (key > samples.back()) return n;
        const size_t hi = std::lower_bound(samples.begin(), samples.end(), key) - samples.begin();
        const size_t lo = hi - 1;
        const double fraction = static_cast<double>(key - samples[lo]) / (samples[hi] - samples[lo]);
        return rank_at(lo) + static_cast<size_t>(fraction * (rank_at(hi) - rank_at(lo)));
    }
    size_t bytes() const { return samples.capacity() * sizeof(int64_t); }
};

enum class Method { ForceTime, ForceDevice, Native, Pgm, Exact, Histogram,
                    PgmLikelihood, ExactLikelihood, HistogramLikelihood };
const std::array<std::string, 9> names{"force_time", "force_device", "native", "pgm", "exact",
                                       "histogram", "pgm_likelihood", "exact_likelihood", "histogram_likelihood"};
bool uses_likelihood(Method m) {
    return m == Method::PgmLikelihood || m == Method::ExactLikelihood || m == Method::HistogramLikelihood;
}
struct Choice {
    Path path;
    int64_t rows, estimate_ns;
    double lower_probability = 0, upper_given_lower = 0;
};

Choice choose(Method method, const Query& q, const Snapshot& s, const PGMStrategy<64>& pgm,
              const Histogram& histogram) {
    if (method == Method::ForceTime) return {Path::Time, -1, 0, 0};
    if (method == Method::ForceDevice) return {Path::Device, -1, 0, 0};
    if (method == Method::Native) return {Path::Native, -1, 0, 0};
    const auto start = Clock::now();
    auto rank = [&](int64_t key) -> int64_t {
        if (method == Method::Exact || method == Method::ExactLikelihood)
            return std::lower_bound(s.times.begin(), s.times.end(), key) - s.times.begin();
        if (method == Method::Histogram || method == Method::HistogramLikelihood)
            return static_cast<int64_t>(histogram.rank(key));
        return static_cast<int64_t>(pgm.estimate_rank(key));
    };
    const int64_t lower = rank(q.w.lo);
    const int64_t count = std::max<int64_t>(0, rank(q.w.hi) - lower);
    // Uniform per-candidate-row cost; no timing data or labels from test windows.
    const Path path = count <= s.frequencies[q.w.device] ? Path::Time : Path::Device;
    double lower_probability = 0, upper_given_lower = 0;
    if (uses_likelihood(method)) {
        const int64_t survivors = static_cast<int64_t>(s.events.size()) - lower;
        lower_probability = static_cast<double>(survivors) / s.events.size();
        upper_given_lower = survivors ? static_cast<double>(count) / survivors : 0;
    }
    return {path, count, elapsed(start), lower_probability, upper_given_lower};
}

void run(const Options& o) {
    const auto staging = fs::path(o.output.string() + ".partial");
    if (fs::exists(o.output)) throw std::runtime_error("output directory already exists");
    if (fs::exists(staging)) throw std::runtime_error("partial output directory exists");
    auto snapshot = generate(o);
    const auto windows = queries(snapshot, o);
    if (o.layout == "shuffled") {
        std::mt19937_64 placement(o.seed ^ 0x428ce074f116ac89ULL);
        std::shuffle(snapshot.events.begin(), snapshot.events.end(), placement);
    }
    uint64_t physical_fingerprint = 14695981039346656037ULL;
    for (const auto& e : snapshot.events)
        physical_fingerprint = (physical_fingerprint ^ static_cast<uint64_t>(e.id)) * 1099511628211ULL;
    auto engine = make_engine(snapshot.events);
    const auto pgm_start = Clock::now();
    PGMStrategy<64> pgm(snapshot.times.data(), snapshot.times.size());
    const auto pgm_build = elapsed(pgm_start);
    const auto hist_start = Clock::now();
    Histogram histogram(snapshot.times, pgm.index_size_bytes());
    const auto hist_build = elapsed(hist_start);

    auto methods = std::vector<Method>{Method::ForceTime, Method::ForceDevice, Method::Native,
                                      Method::Pgm, Method::Exact, Method::Histogram};
    if (engine->supports_likelihood())
        methods.insert(methods.end(), {Method::PgmLikelihood, Method::ExactLikelihood, Method::HistogramLikelihood});
    std::vector<std::string> native(windows.size());
    std::vector<std::array<std::string, names.size()>> hints(windows.size());
    auto check = [](const Query& q, const Result& r) {
        if (r.matched != q.matched || r.checksum != q.checksum)
            throw std::runtime_error("wrong aggregate in hour " + std::to_string(q.hour));
    };
    for (size_t i = 0; i < windows.size(); ++i) {
        const auto& q = windows[i];
        if (engine->explain(q.w, Path::Time) != "time" || engine->explain(q.w, Path::Device) != "device")
            throw std::runtime_error("controlled access path verification failed");
        native[i] = engine->explain(q.w, Path::Native);
        for (auto m : methods) {
            if (uses_likelihood(m)) {
                const auto c = choose(m, q, snapshot, pgm, histogram);
                hints[i][static_cast<size_t>(m)] =
                    engine->explain_likelihood(q.w, c.lower_probability, c.upper_given_lower);
            }
        }
        for (auto path : {Path::Native, Path::Time, Path::Device}) check(q, engine->run(q.w, path));
    }

    if (!staging.parent_path().empty()) fs::create_directories(staging.parent_path());
    if (!fs::create_directory(staging)) throw std::runtime_error("partial output directory exists");
    std::ofstream meta(staging / "metadata.csv");
    meta.exceptions(std::ios::badbit | std::ios::failbit);
    meta << "field,value\nversion," << engine->version() << "\nn," << o.n << "\ngroups," << groups
         << "\nseed," << o.seed << "\nrepeats," << o.repeats << "\nhours," << hours
         << "\nwindows_per_regime," << o.per_regime << "\nsnapshot_fingerprint," << snapshot.fingerprint
         << "\nlayout," << o.layout << "\nphysical_fingerprint," << physical_fingerprint
         << "\npgm_bytes," << pgm.index_size_bytes() << "\npgm_build_ns," << pgm_build
         << "\nhistogram_bytes," << histogram.bytes() << "\nhistogram_build_ns," << hist_build
         << "\nsorted_timestamp_bytes," << o.n * sizeof(int64_t)
         << "\ndevice_counts_bytes," << sizeof(snapshot.frequencies) << '\n';
    meta.close();
    std::ofstream csv(staging / "trials.csv");
    csv.exceptions(std::ios::badbit | std::ios::failbit);
    csv << "engine,seed,window_id,regime,repeat,lo,hi,device,actual_time_rows,device_rows,matched_rows,"
           "method,chosen_path,estimated_time_rows,estimate_ns,prepare_ns,execute_ns,checksum\n";
    std::vector<size_t> order(windows.size());
    std::iota(order.begin(), order.end(), 0);
    std::mt19937_64 win_rng(o.seed + 37);
    for (unsigned rep = 0; rep < o.repeats; ++rep) {
        std::shuffle(order.begin(), order.end(), win_rng);
        for (const auto i : order) {
            const Query& q = windows[i];
            // Preserve relative order of all shared methods even with the extra SQLite policy.
            std::mt19937_64 method_rng(o.seed ^ (uint64_t(rep + 1) << 32) ^ (i + 19));
            auto trial = methods;
            std::shuffle(trial.begin(), trial.begin() + 6, method_rng);
            for (size_t j = 6; j < trial.size(); ++j) {
                auto pos = std::uniform_int_distribution<size_t>(0, j)(method_rng);
                std::rotate(trial.begin() + pos, trial.begin() + j, trial.begin() + j + 1);
            }
            for (auto method : trial) {
                const auto c = choose(method, q, snapshot, pgm, histogram);
                if ((method == Method::Exact || method == Method::ExactLikelihood) && c.rows != q.time_rows)
                    throw std::runtime_error("exact range differs from generated snapshot");
                const bool hinted = uses_likelihood(method);
                auto r = hinted ? engine->run_likelihood(q.w, c.lower_probability, c.upper_given_lower)
                                : engine->run(q.w, c.path);
                check(q, r);
                std::string path = hinted ? hints[i][static_cast<size_t>(method)] : (c.path == Path::Native ? native[i] :
                                          (c.path == Path::Time ? "time" : "device"));
                csv << EVENT_ENGINE_NAME << ',' << o.seed << ',' << q.hour << ',' << regimes[snapshot.regime[q.hour]]
                    << ',' << rep << ',' << q.w.lo << ',' << q.w.hi << ',' << q.w.device << ',' << q.time_rows
                    << ',' << q.device_rows << ',' << r.matched << ',' << names[static_cast<size_t>(method)]
                    << ',' << path << ',';
                if (c.rows >= 0) csv << c.rows;
                csv << ',' << c.estimate_ns << ',' << r.prepare_ns << ',' << r.execute_ns << ',' << r.checksum << '\n';
            }
        }
    }
    csv.close();
    fs::rename(staging, o.output);
    std::cout << engine->version() << ": " << windows.size() << " windows x " << o.repeats
              << " repeats saved to " << o.output << '\n';
}
}  // namespace
}  // namespace eventstudy

int main(int argc, char** argv) {
    try { eventstudy::run(eventstudy::parse(argc, argv)); }
    catch (const std::exception& e) { std::cerr << e.what() << '\n'; return 1; }
}
