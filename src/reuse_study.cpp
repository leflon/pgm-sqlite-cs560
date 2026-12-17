#include "reuse_study.hpp"
#include "metadata_selector.hpp"
#include "online_selector.hpp"

#include <array>
#include <charconv>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <limits>
#include <numeric>

namespace reuse {
namespace {
using study::Clock;
using study::ns_since;
namespace fs = std::filesystem;

constexpr size_t budget_bytes = 64 * 1024;
const std::array<study::Candidate, 3> candidates{{{"binary", 0}, {"pgm", 64}, {"sparse", 123}}};
const std::array<std::string, 3> names{"binary", "pgm64", "sparse123"};
using CandidateOrder = std::array<size_t, 3>;
constexpr std::array<CandidateOrder, 6> calibration_permutations{{
    {0, 1, 2}, {0, 2, 1}, {1, 0, 2}, {1, 2, 0}, {2, 0, 1}, {2, 1, 0}
}};

CandidateOrder balanced_order(uint64_t seed, size_t repeat) {
    auto cycle = calibration_permutations;
    std::mt19937_64 rng(seed + repeat / cycle.size());
    std::shuffle(cycle.begin(), cycle.end(), rng);
    return cycle[repeat % cycle.size()];
}

struct Options {
    std::string source;
    std::string metadata_model;
    std::string previous_model;
    std::string rank_model, basic_model, compare_rank;
    std::optional<size_t> rank_budget;
    std::optional<std::string> rank_fallback;
    bool online = false, paired_online = false;
    std::optional<size_t> metadata_control;
    bool record_key_stats = false;
    bool balanced_calibration = false;
    bool budget_sweep = false;
    size_t batch_size = 1;
    bool center_unsigned = false;
    size_t first_repeat = 0;
    fs::path output;
    size_t rows = 1'000'000, repeats = 3, cal_queries = 2048;
    uint64_t seed = 560;
    std::vector<size_t> horizons{1000, 10000, 100000, 400000, 1000000};
};

uint64_t number(const std::string& value, bool allow_zero = false) {
    uint64_t parsed = 0;
    const auto* end = value.data() + value.size();
    const auto result = std::from_chars(value.data(), end, parsed);
    if (result.ec != std::errc{} || result.ptr != end || (!allow_zero && !parsed))
        throw std::invalid_argument("invalid integer: " + value);
    return parsed;
}

Options options(int argc, char** argv) {
    Options o;
    for (int i = 1; i < argc; ++i) {
        const std::string flag(argv[i]);
        if (++i == argc) throw std::invalid_argument("missing value for " + flag);
        const std::string value(argv[i]);
        if (flag == "--source") o.source = value;
        else if (flag == "--metadata-model") o.metadata_model = value;
        else if (flag == "--compare-metadata") o.previous_model = value;
        else if (flag == "--rank-model") o.rank_model = value;
        else if (flag == "--compare-rank") o.compare_rank = value;
        else if (flag == "--rank-online" && (value == "1" || value == "paired")) {
            o.online = true;
            o.paired_online = value == "paired";
        }
        else if (flag == "--basic-model") o.basic_model = value;
        else if (flag == "--budget-bytes") o.rank_budget = number(value, true);
        else if (flag == "--rank-fallback" && (value == "binary" || value == "next")) o.rank_fallback = value;
        else if (flag == "--metadata-control") {
            const auto it = std::find(names.begin(), names.end(), value);
            if (it == names.end()) throw std::invalid_argument("unknown fixed metadata control: " + value);
            o.metadata_control = static_cast<size_t>(it - names.begin());
        }
        else if (flag == "--record-key-stats" && value == "1") o.record_key_stats = true;
        else if (flag == "--balanced-calibration" && value == "1") o.balanced_calibration = true;
        else if (flag == "--budget-sweep" && value == "1") o.budget_sweep = true;
        else if (flag == "--batch-size") o.batch_size = number(value);
        else if (flag == "--center-unsigned" && value == "1") o.center_unsigned = true;
        else if (flag == "--first-repeat") o.first_repeat = number(value, true);
        else if (flag == "--rows" || flag == "--n") o.rows = number(value);
        else if (flag == "--repeats") o.repeats = number(value);
        else if (flag == "--seed") o.seed = number(value, true);
        else if (flag == "--calibration-queries") o.cal_queries = number(value);
        else if (flag == "--output-dir") o.output = value;
        else if (flag == "--horizons") {
            o.horizons.clear();
            size_t begin = 0;
            while (true) {
                const auto end = value.find(',', begin);
                const size_t h = number(value.substr(begin, end - begin));
                if (!o.horizons.empty() && h <= o.horizons.back())
                    throw std::invalid_argument("horizons must be strictly increasing");
                o.horizons.push_back(h);
                if (end == std::string::npos) break;
                begin = end + 1;
            }
        } else throw std::invalid_argument("unknown option: " + flag);
    }
    if (o.source.empty() || o.output.empty()) throw std::invalid_argument("specify --source and --output-dir");
    if (o.metadata_control && o.metadata_model.empty()) throw std::invalid_argument("specify --metadata-model for --metadata-control");
    if (!o.previous_model.empty() && (!o.metadata_control || o.metadata_model.empty()))
        throw std::invalid_argument("--compare-metadata requires --metadata-model and --metadata-control");
    if (o.budget_sweep && (o.metadata_model.empty() || o.metadata_control || !o.previous_model.empty()))
        throw std::invalid_argument("--budget-sweep requires a single --metadata-model without a control");
    if (o.first_repeat && !o.budget_sweep)
        throw std::invalid_argument("--first-repeat requires --budget-sweep");
    if (o.batch_size > 65536 || (o.batch_size > 1 && !o.budget_sweep && o.rank_model.empty()))
        throw std::invalid_argument("--batch-size must be 1..65536 and requires --budget-sweep or --rank-model for batches");
    if (!o.basic_model.empty() && (!o.budget_sweep || o.rank_model.empty()))
        throw std::invalid_argument("--basic-model requires --rank-model and --budget-sweep");
    if (o.rank_budget && (o.rank_model.empty() || o.budget_sweep))
        throw std::invalid_argument("--budget-bytes requires standalone --rank-model");
    if (o.rank_fallback && (o.rank_model.empty() || o.budget_sweep))
        throw std::invalid_argument("--rank-fallback requires standalone --rank-model");
    if (o.online && (o.rank_model.empty() || o.budget_sweep || o.rank_fallback))
        throw std::invalid_argument("--rank-online requires standalone --rank-model without --rank-fallback");
    if (o.paired_online && o.rank_budget && !radix::budget_bits(*o.rank_budget))
        throw std::invalid_argument("paired online comparison needs room for RBS");
    if (!o.compare_rank.empty() && !o.paired_online)
        throw std::invalid_argument("--compare-rank requires --rank-online paired");
    if (!o.rank_model.empty() && (o.balanced_calibration || (!o.budget_sweep && !o.metadata_model.empty())))
        throw std::invalid_argument("rank selection cannot be combined with training or a standalone metadata run");
    if (o.balanced_calibration && (!o.metadata_model.empty() || o.repeats % calibration_permutations.size() != 0))
        throw std::invalid_argument("balanced calibration requires training in whole groups of six repeats");
    if (o.source.rfind("osm:", 0) == 0) throw std::invalid_argument("reuse expects a key/value dataset");
    if (o.seed == UINT64_MAX || o.first_repeat > (UINT64_MAX - o.seed - 1) / 2 ||
        o.repeats - 1 > (UINT64_MAX - o.seed - 1) / 2 - o.first_repeat)
        throw std::invalid_argument("trial seeds would overlap on wraparound");
    return o;
}

struct Probe {
    size_t order, bytes;
    uint64_t setup_ns, read_ns, checksum;
};
using Samples = std::array<Probe, 3>;

struct Choice { size_t candidate; uint64_t selection_ns; };

Choice choose(const Samples& samples, size_t cal_count, size_t horizon) {
    const auto start = Clock::now();
    long double best = std::numeric_limits<long double>::infinity();
    size_t chosen = 0;
    for (size_t k = 0; k < samples.size(); ++k) {
        const auto& p = samples[k];
        if (p.bytes > budget_bytes) continue;
        const long double prediction = p.setup_ns + static_cast<long double>(p.read_ns) * horizon / cal_count;
        if (prediction < best) { best = prediction; chosen = k; }
    }
    return {chosen, ns_since(start)};
}

// The stored value for every duplicate of a sampled key must be fetched, too.
uint64_t reference_sum(const Dataset& ds, const std::vector<Query>& points) {
    uint64_t sum = 0;
    for (const auto& q : points) {
        const auto range = std::equal_range(ds.keys.begin(), ds.keys.end(), q.a);
        for (auto it = range.first; it != range.second; ++it)
            sum += static_cast<uint64_t>(ds.values[it - ds.keys.begin()]) + 1;
    }
    return sum;
}

struct Block {
    std::vector<Query> points;
    uint64_t checksum;
};

std::vector<Block> test_blocks(const Dataset& ds, const std::vector<size_t>& horizons, uint64_t seed) {
    const auto all = make_point_workload(ds, horizons.back(), seed);
    std::vector<Block> blocks;
    size_t begin = 0;
    for (size_t horizon : horizons) {
        auto& b = blocks.emplace_back();
        b.points.assign(all.begin() + begin, all.begin() + horizon);
        b.checksum = reference_sum(ds, b.points);
        begin = horizon;
    }
    return blocks;
}

struct Trajectory { size_t candidate; bool selector; };

void run_trial(const Dataset& ds, const Options& o, size_t repeat, std::ostream& probes, std::ostream& trials) {
    const uint64_t cal_seed = o.seed + 2 * repeat, eval_seed = cal_seed + 1;
    // Randomization of measurement order is independent of both query streams.
    std::mt19937_64 order_rng(cal_seed ^ 0xb5ad4eceda1ce2a9ULL);
    auto start_cal = Clock::now();
    const auto calibration = make_point_workload(ds, o.cal_queries, cal_seed);
    CandidateOrder order{0, 1, 2};
    std::shuffle(order.begin(), order.end(), order_rng);
    if (o.balanced_calibration) {
        // Shuffle a complete cycle independently. Consuming the legacy shuffle above
        // keeps evaluation arm slots identical for balanced and ordinary measurements.
        order = balanced_order(o.seed ^ 0x5d6a64f29ece5d37ULL, repeat);
    }
    Samples samples{};
    for (size_t i = 0; i < order.size(); ++i) {
        const size_t k = order[i];
        auto setup = Clock::now();
        auto session = open_session(ds, candidates[k]);
        const uint64_t setup_ns = ns_since(setup);
        auto read = Clock::now();
        const uint64_t checksum = session->read(calibration);
        const uint64_t read_ns = ns_since(read);
        samples[k] = {i, session->index_bytes(), setup_ns, read_ns, checksum};
    } // All sampled indexes and connections are destroyed before calibration stops.
    const uint64_t cal_ns = ns_since(start_cal);
    std::vector<Choice> decisions;
    for (const auto horizon : o.horizons) decisions.push_back(choose(samples, o.cal_queries, horizon));
    const auto dataset = study::csv_field(ds.name);
    const uint64_t cal_reference = reference_sum(ds, calibration);
    for (size_t i = 0; i < order.size(); ++i) {
        auto k = order[i];
        const auto& p = samples[k];
        if (p.checksum != cal_reference) throw std::runtime_error("incorrect calibration checksum: " + names[k]);
        probes << dataset << ',' << ds.size() << ',' << o.seed << ',' << repeat << ',' << cal_seed << ','
               << o.cal_queries << ',' << p.order << ',' << names[k] << ',' << p.bytes << ',' << p.setup_ns
               << ',' << p.read_ns << ',' << p.checksum << ',' << cal_ns << '\n';
    }
    probes.flush();
    std::cout << "repeat " << repeat + 1 << '/' << o.repeats << ", choices:";
    for (size_t j = 0; j < decisions.size(); ++j)
        std::cout << ' ' << o.horizons[j] << '=' << names[decisions[j].candidate];
    std::cout << std::endl;

    // Generate the test stream only after the selector has committed to every choice.
    const auto blocks = test_blocks(ds, o.horizons, eval_seed);
    std::vector<Trajectory> runs;
    for (size_t k = 0; k < candidates.size(); ++k) {
        runs.push_back({k, false});
        runs.push_back({k, true});
    }
    // Shuffle the full six slots before skipping unused selector trajectories.
    std::shuffle(runs.begin(), runs.end(), order_rng);
    for (size_t run_order = 0; run_order < runs.size(); ++run_order) {
        const auto run = runs[run_order];
        const size_t k = run.candidate;
        size_t limit = o.horizons.size();
        if (run.selector) {
            while (limit && decisions[limit - 1].candidate != k) --limit;
            if (!limit) continue;
        }
        const auto setup = Clock::now();
        auto session = open_session(ds, candidates[k]);
        const uint64_t setup_ns = ns_since(setup);
        if (session->index_bytes() != samples[k].bytes)
            throw std::runtime_error("deployment size differs from calibration");
        uint64_t read_ns = 0, checksum = 0;
        for (size_t j = 0; j < limit; ++j) {
            auto read = Clock::now();
            const auto result = session->read(blocks[j].points);
            read_ns += ns_since(read);
            if (result != blocks[j].checksum) throw std::runtime_error("incorrect held-out checksum: " + names[k]);
            checksum += result;
            if (run.selector && k != decisions[j].candidate) continue;
            const uint64_t calibration_ns = run.selector ? cal_ns : 0;
            const uint64_t selection_ns = run.selector ? decisions[j].selection_ns : 0;
            trials << dataset << ',' << ds.size() << ',' << o.seed << ',' << repeat << ',' << eval_seed << ','
                   << o.horizons[j] << ',' << (run.selector ? "selector" : names[k]) << ',' << names[k] << ','
                   << samples[k].bytes << ',' << setup_ns << ',' << read_ns << ',' << calibration_ns << ','
                   << selection_ns << ',' << setup_ns + read_ns + selection_ns + calibration_ns << ','
                   << checksum << ',' << run_order << '\n';
        }
        trials.flush();
        std::cout << "  " << (run.selector ? "selector/" : "fixed/") << names[k]
                  << " finished " << o.horizons[limit - 1] << " lookups" << std::endl;
    }
}

struct PathCost {
    size_t deployed, bytes;
    uint64_t setup, read, checksum;
    size_t statements;
};

template<class Prediction>
study::Candidate rank_arm(const Prediction& p, size_t id) {
    if (id == 3) return {"rbs", p.bits};
    if (id == 2) return {"sparse", p.stride};
    return candidates.at(id);
}

std::vector<PathCost> measure_path(const Dataset& ds, const study::Candidate& arm, size_t requested,
                                   const std::vector<Block>& blocks, size_t limit, bool fallback = false,
                                   size_t cap = budget_bytes, size_t batch_size = 1,
                                   const rank_cost::Pick* rank = nullptr) {
    std::vector<PathCost> costs;
    costs.reserve(limit);
    size_t deployed = requested;
    auto start = Clock::now();
    auto session = open_session(ds, arm, batch_size > 1);
    if (fallback && session->index_bytes() > cap) {
        // Release the rejected index before building its predicted replacement.
        // Legacy selectors and unexpected allocation overruns use zero-byte Binary.
        session.reset();
        deployed = rank && requested == 1 ? rank->on_pgm_reject : 0;
        if (deployed) {
            session = open_session(ds, rank_arm(*rank, deployed), batch_size > 1);
            if (session->index_bytes() > cap) {
                session.reset();
                deployed = 0;
            }
        }
        if (!deployed) session = open_session(ds, candidates[0], batch_size > 1);
    }
    std::vector<int64_t> packed(batch_size > 1 ? batch_size : 0);
    const auto setup = ns_since(start);
    uint64_t read = 0, checksum = 0;
    size_t statements = 0;
    for (size_t j = 0; j < limit; ++j) {
        const auto& points = blocks[j].points;
        start = Clock::now();
        uint64_t sum = 0;
        if (batch_size == 1) {
            sum = session->read(points);
            statements += points.size();
        } else {
            // Flush at each measurement horizon, including the short final batch.
            for (size_t offset = 0; offset < points.size(); offset += batch_size) {
                const size_t count = std::min(batch_size, points.size() - offset);
                for (size_t i = 0; i < count; ++i) packed[i] = points[offset+i].a;
                sum += session->read_batch(packed.data(), count);
                ++statements;
            }
        }
        read += ns_since(start);
        if (sum != blocks[j].checksum) throw std::runtime_error("metadata selection returned incorrect rows");
        checksum += sum;
        costs.push_back({deployed, session->index_bytes(), setup, read, checksum, statements});
    }
    return costs;
}

std::ofstream candidate_file(const fs::path& stage, bool batch = false) {
    std::ofstream f(stage / "candidates.csv");
    f.exceptions(std::ios::failbit | std::ios::badbit);
    f << "dataset,n,seed,repeat,eval_seed,queries,arm,index_bytes,setup_ns,read_ns,total_ns,checksum,run_order";
    if (batch) f << ",batch_size,statements";
    f << '\n';
    return f;
}

void record_candidate(std::ostream& f, const Dataset& ds, const Options& o, size_t rep, size_t j,
                      const std::string& name, const PathCost& c, size_t slot) {
    f << study::csv_field(ds.name) << ',' << ds.size() << ',' << o.seed << ',' << rep << ','
      << o.seed + 2 * rep + 1 << ',' << o.horizons[j] << ',' << name << ',' << c.bytes << ','
      << c.setup << ',' << c.read << ',' << c.setup + c.read << ',' << c.checksum << ',' << slot;
    if (o.batch_size > 1) f << ',' << o.batch_size << ',' << c.statements;
    f << '\n';
}

std::string arm_name(const study::Candidate& arm) {
    return arm.strategy == "binary" ? arm.strategy : arm.strategy + std::to_string(arm.parameter);
}

struct SwitchEvent {
    size_t after, served, threshold, from, requested, bytes;
    uint64_t build_ns;
};

struct OnlinePoint {
    PathCost cost;
    uint64_t decision_ns;
    size_t switches, rejects;
};

// The benchmark supplies checkpoints for reporting only. Switching happens
// before the next SQL execution, based solely on completed probes.
struct OnlinePath {
    rank_cost::Forecast forecast;
    std::vector<SwitchEvent> events;
    std::vector<OnlinePoint> points;
};

OnlinePath measure_online(const Dataset& ds, const rank_cost::Model& model, size_t cap,
                          size_t batch_size, const std::vector<Block>& blocks) {
    OnlinePath path;
    path.events.reserve(8);
    auto start = Clock::now();
    path.forecast = rank_cost::forecast(ds.keys, cap, model);
    rank_cost::OnlineSelector policy(path.forecast, cap);
    uint64_t decision = ns_since(start);
    start = Clock::now();
    auto session = open_session(ds, candidates[0], batch_size > 1);
    std::vector<int64_t> packed(batch_size > 1 ? batch_size : 0);
    std::vector<Query> slice;
    uint64_t setup = ns_since(start), elapsed = setup + decision, checksum = 0;
    size_t done = 0, served = 0, statements = 0, switches = 0, rejects = 0;
    for (const auto& block : blocks) {
        const auto read_start = Clock::now();
        uint64_t sum = 0;
        const auto& points = block.points;
        for (size_t offset = 0; offset < points.size();) {
            if (served >= policy.threshold()) {
                const auto review = Clock::now();
                const size_t from = policy.current(), threshold = policy.threshold();
                size_t id = policy.next(served);
                uint64_t builds = 0;
                do {
                    const auto arm = rank_arm(path.forecast, id);
                    const auto t = Clock::now();
                    session->replace_index(arm);
                    const size_t bytes = session->index_bytes();
                    const auto ns = ns_since(t);
                    builds += ns;
                    path.events.push_back({done, served, threshold, from, id, bytes, ns});
                    if (bytes <= cap) break;
                    ++rejects;
                    policy.reject(id);
                    id = policy.next(served);
                } while (true);
                if (id != from) ++switches;
                policy.activate(id);
                served = 0;
                setup += builds;
                decision += ns_since(review) - builds;
            }
            const size_t remaining = points.size() - offset;
            size_t count;
            if (batch_size > 1) {
                count = std::min(batch_size, remaining);
                for (size_t i = 0; i < count; ++i) packed[i] = points[offset+i].a;
                sum += session->read_batch(packed.data(), count);
                ++statements;
            } else {
                // Scalar adapters may execute several statements in one call.
                count = std::min(remaining, policy.threshold() - served);
                if (count == points.size()) sum += session->read(points);
                else {
                    slice.assign(points.begin() + offset, points.begin() + offset + count);
                    sum += session->read(slice);
                }
                statements += count;
            }
            offset += count;
            done += count;
            served += count;
        }
        elapsed += ns_since(read_start);
        if (sum != block.checksum || session->index_bytes() > cap)
            throw std::runtime_error("online result or retained buffer mismatch");
        checksum += sum;
        path.points.push_back({{policy.current(), session->index_bytes(), setup,
                                elapsed - setup - decision, checksum, statements},
                               decision, switches, rejects});
    }
    return path;
}

// Run one continuous online trajectory per cap. The paired experiment also
// times a fixed RBS and the ordinary selector given each stopping point.
void run_online(const Dataset& ds, const Options& o, const fs::path& stage) {
    if (ds.size() != o.rows)
        throw std::invalid_argument("online snapshot does not contain the requested number of rows");
    const auto model = rank_cost::load(o.rank_model, ds.size());
    std::optional<rank_cost::Model> reference;
    if (!o.compare_rank.empty()) reference = rank_cost::load(o.compare_rank, ds.size());
    std::cout << "Snapshot rows " << ds.size() << ", model rows " << model.training_rows;
    if (reference) std::cout << ", reference rows " << reference->training_rows;
    std::cout << std::endl;
    if (o.paired_online && !model.has_rbs)
        throw std::invalid_argument("paired online comparison requires an RBS rank model");
    std::vector<size_t> caps{o.rank_budget.value_or(budget_bytes)};
    if (o.paired_online && !o.rank_budget) caps = {4096, 8192, 16384, 32768, 65536};
    std::ofstream out(stage / "rank_online.csv"), trace(stage / "rank_switches.csv");
    out.exceptions(std::ios::badbit | std::ios::failbit);
    trace.exceptions(std::ios::badbit | std::ios::failbit);
    out << "repeat,eval_seed,cap_bytes,queries,policy,chosen,index_bytes,decision_ns,setup_ns,read_ns,"
           "total_ns,checksum,batch_size,statements,switches,rejects,run_order\n";
    const char* trace_header = "repeat,eval_seed,cap_bytes,after,served,threshold,from_arm,requested,index_bytes,rejected,build_ns\n";
    trace << trace_header;
    std::ofstream reference_trace;
    if (reference) {
        reference_trace.exceptions(std::ios::badbit | std::ios::failbit);
        reference_trace.open(stage / "rank_reference_switches.csv");
        reference_trace << trace_header;
    }
    for (size_t rep = 0; rep < o.repeats; ++rep) {
        const auto seed = o.seed + 2*rep + 1;
        const auto blocks = test_blocks(ds, o.horizons, seed);
        std::mt19937_64 rng((o.seed + 2*(rep/2)) ^ 0x8ebc6af09c88c6e3ULL);
        auto order = caps;
        std::shuffle(order.begin(), order.end(), rng);
        if (rep % 2) std::reverse(order.begin(), order.end());
        for (auto cap : order) {
            auto record = [&](size_t j, const char* policy, const std::string& arm, const PathCost& c,
                              uint64_t fee, size_t switches, size_t rejects, size_t slot) {
                if (c.bytes > cap) throw std::runtime_error("retained index exceeds budget");
                out << rep << ',' << seed << ',' << cap << ',' << o.horizons[j] << ',' << policy << ',' << arm
                    << ',' << c.bytes << ',' << fee << ',' << c.setup << ',' << c.read << ','
                    << fee + c.setup + c.read << ',' << c.checksum << ',' << o.batch_size << ','
                    << c.statements << ',' << switches << ',' << rejects << ',' << slot << '\n';
            };
            // Reuse the exact same SQL measurements when the informed model
            // requests the same path for several horizons or selects fixed RBS.
            constexpr size_t online = 4, other = 5, rbs = rank_cost::OnlineSelector::rbs;
            std::vector<size_t> runs{online};
            if (reference) runs.push_back(other);
            std::vector<rank_cost::Pick> known;
            std::vector<uint64_t> fees;
            if (o.paired_online) {
                runs.push_back(rbs);
                for (auto h : o.horizons) {
                    const auto t = Clock::now();
                    const auto p = rank_cost::choose(ds.keys, h, cap, model);
                    const auto fee = ns_since(t);
                    fees.push_back(fee);
                    known.push_back(p);
                    if (std::find(runs.begin(), runs.end(), p.candidate) == runs.end())
                        runs.push_back(p.candidate);
                }
                std::mt19937_64 shuffle_rng((seed - 2*(rep%2)) ^ (cap * 0x9e3779b97f4a7c15ULL));
                std::shuffle(runs.begin(), runs.end(), shuffle_rng);
                if (rep % 2) std::reverse(runs.begin(), runs.end());
            }
            for (size_t slot = 0; slot < runs.size(); ++slot) {
                const size_t id = runs[slot];
                if (id == online || id == other) {
                    const auto path = measure_online(ds, id == online ? model : *reference, cap, o.batch_size, blocks);
                    auto& events = id == online ? trace : reference_trace;
                    auto name = [&](size_t k) { return arm_name(rank_arm(path.forecast, k)); };
                    for (const auto& ev : path.events)
                        events << rep << ',' << seed << ',' << cap << ',' << ev.after << ',' << ev.served
                              << ',' << ev.threshold << ',' << name(ev.from) << ',' << name(ev.requested)
                              << ',' << ev.bytes << ',' << (ev.bytes > cap) << ',' << ev.build_ns << '\n';
                    for (size_t j = 0; j < path.points.size(); ++j) {
                        const auto& p = path.points[j];
                        record(j, id == online ? "online" : "reference", name(p.cost.deployed),
                               p.cost, p.decision_ns, p.switches, p.rejects, slot);
                    }
                    continue;
                }
                size_t limit = blocks.size();
                if (id != rbs) while (known.at(limit-1).candidate != id) --limit;
                const auto& p = known[limit-1];
                const auto arm = rank_arm(p, id);
                const auto costs = measure_path(ds, arm, id, blocks, limit, true, cap, o.batch_size, &p);
                for (size_t j = 0; j < limit; ++j) {
                    const auto& c = costs[j];
                    const auto name = arm_name(rank_arm(p, c.deployed));
                    if (id == rbs) record(j, "rbs", name, c, 0, 0, 0, slot);
                    if (known[j].candidate != id) continue;
                    if (c.deployed != id && c.deployed != known[j].on_pgm_reject) {
                        // Different horizons can have different runner-ups.
                        const auto alt = measure_path(ds, arm, id, blocks, j+1, true, cap,
                                                      o.batch_size, &known[j]).back();
                        record(j, "known", arm_name(rank_arm(known[j], alt.deployed)), alt, fees[j], 0, 1, slot);
                    } else record(j, "known", name, c, fees[j], 0, c.deployed != id, slot);
                }
            }
            out.flush();
            trace.flush();
            std::cout << "online repeat " << rep << " cap " << cap << " complete" << std::endl;
        }
    }
}

// Live single-policy mode. Build a replacement only after an allocation
// exceeds the cap. Charge all setup work before the first lookup.
void run_rank(const Dataset& ds, const Options& o, const fs::path& stage) {
    const auto model = rank_cost::load(o.rank_model, ds.size());
    const size_t cap = o.rank_budget.value_or(budget_bytes);
    std::ofstream output(stage / "rank_live.csv");
    output.exceptions(std::ios::badbit | std::ios::failbit);
    output << "repeat,eval_seed,queries,cap_bytes,requested,chosen,index_bytes,decision_ns,setup_ns,read_ns,total_ns,checksum,"
              "on_pgm_reject,batch_size,statements\n";
    for (size_t rep = 0; rep < o.repeats; ++rep) {
        const auto seed = o.seed + 2*rep + 1;
        for (auto h : o.horizons) {
            const auto start = Clock::now();
            auto p = rank_cost::choose(ds.keys, h, cap, model);
            if (o.rank_fallback == "binary") p.on_pgm_reject = 0;
            const auto fee = ns_since(start);
            const auto k = p.candidate;
            const auto arm = rank_arm(p, k);
            const auto requested = arm_name(arm);
            const auto c = measure_path(ds, arm, k, test_blocks(ds, {h}, seed), 1, true, cap, o.batch_size, &p).front();
            output << rep << ',' << seed << ',' << h << ',' << cap << ',' << requested << ','
                   << arm_name(rank_arm(p, c.deployed)) << ',' << c.bytes << ',' << fee << ','
                   << c.setup << ',' << c.read << ',' << c.setup + c.read + fee << ',' << c.checksum << ','
                   << arm_name(rank_arm(p, p.on_pgm_reject)) << ',' << o.batch_size << ',' << c.statements << '\n';
        }
    }
}

// Fixed experimental controls, not a search for the fastest stride. Matching
// uses only the PGM allocation, never the lookup times or the held-out keys.
void sweep_budgets(const Dataset& ds, const Options& o, const fs::path& stage) {
    const auto model = metadata::load(o.metadata_model);
    const auto pgm_bytes = open_session(ds, candidates[1])->index_bytes();
    const std::array<size_t, 6> budgets{4096, 8192, 16384, 32768, 65536, pgm_bytes};
    std::vector<std::pair<std::string, rank_cost::Model>> alternatives;
    bool with_rbs = false;
    std::ofstream extra;
    if (!o.rank_model.empty()) {
        alternatives.emplace_back("rank", rank_cost::load(o.rank_model, ds.size()));
        with_rbs = alternatives.front().second.has_rbs;
        if (with_rbs) {
            auto base = alternatives.front().second;
            if (base.use_margin) {
                base.use_margin = false;
                alternatives.emplace_back("rank_raw", base);
            }
            base.has_rbs = false;
            alternatives.emplace_back("rank_base", base);
        }
        if (!o.basic_model.empty()) alternatives.emplace_back("basic", rank_cost::load(o.basic_model, ds.size()));
        extra.exceptions(std::ios::badbit | std::ios::failbit);
        extra.open(stage / "rank.csv");
        extra << "repeat,eval_seed,queries,policy,cap_bytes,stride,requested,decision_ns,pgm_delta_ns,sparse_delta_ns,"
                 "size_estimate";
        if (with_rbs) extra << ",rbs_bits,rbs_delta_ns,rbs_margin_ns,collision_1,collision_4,collision_16";
        if (alternatives.front().second.all_margins) extra << ",pgm_margin_ns,sparse_margin_ns";
        extra << ",on_pgm_reject\n" << std::setprecision(17);
        std::ofstream features(stage / "rank_features.csv");
        features.exceptions(std::ios::failbit | std::ios::badbit);
        features << "duplicate,local_bend,span_skew,p50_1,p90_1,over_1,p50_2,p90_2,over_2,p50_4,p90_4,over_4\n";
        const auto f = rank_cost::describe(ds.keys);
        features << std::setprecision(17);
        for (size_t i = 0; i < f.size(); ++i) features << f[i] << (i+1 == f.size() ? '\n' : ',');
    }
    std::vector<study::Candidate> arms{candidates[0], candidates[1]};
    for (size_t cap : budgets) {
        const size_t slots = cap / sizeof(int64_t);
        if (!slots) throw std::runtime_error("cannot match an empty PGM allocation");
        const size_t stride = ds.size() / slots + (ds.size() % slots != 0);
        if (std::none_of(arms.begin() + 2, arms.end(), [stride](const auto& a) {
                return a.strategy == "sparse" && a.parameter == stride;
            }))
            arms.push_back({"sparse", stride});
        const auto bits = with_rbs ? radix::budget_bits(cap) : 0;
        if (bits && std::none_of(arms.begin(), arms.end(), [bits](const auto& a) {
                return a.strategy == "rbs" && a.parameter == bits;
            }))
            arms.push_back({"rbs", bits});
    }
    auto raw = candidate_file(stage, o.batch_size > 1);
    std::ofstream decisions(stage / "decisions.csv");
    decisions.exceptions(std::ios::failbit | std::ios::badbit);
    decisions << "repeat,eval_seed,queries,profile,requested,decision_ns\n";
    std::cout << engine_version() << ", " << ds.name << ", " << ds.size() << " keys" << std::endl;
    for (size_t rep = o.first_repeat; rep < o.first_repeat + o.repeats; ++rep) {
        const auto seed = o.seed + 2 * rep + 1;
        for (auto h : o.horizons) {
            const auto start = Clock::now();
            const auto pick = metadata::choose(ds.keys, h, model);
            const auto fee = ns_since(start);
            decisions << rep << ',' << seed << ',' << h << ',' << study::csv_field(model[pick.profile].name)
                      << ',' << names[pick.candidate] << ',' << fee << '\n';
            for (size_t b = 0; b < budgets.size() && !alternatives.empty(); ++b) {
                const size_t cap = budgets[(b+rep) % budgets.size()];
                for (size_t i = 0; i < alternatives.size(); ++i) {
                    const auto& [policy, alt] = alternatives[(i+rep+b) % alternatives.size()];
                    const auto t = Clock::now();
                    const auto p = rank_cost::choose(ds.keys, h, cap, alt);
                    const auto price = ns_since(t);
                    extra << rep << ',' << seed << ',' << h << ',' << policy << ',' << cap << ',' << p.stride << ','
                          << arm_name(rank_arm(p, p.candidate))
                          << ',' << price << ',' << p.pgm_delta << ',' << p.sparse_delta << ',' << p.pgm_size_estimate;
                    if (with_rbs) {
                        extra << ',' << p.bits << ',' << p.rbs_delta << ',' << p.rbs_margin;
                        for (auto v : p.collision) extra << ',' << v;
                    }
                    if (alternatives.front().second.all_margins)
                        extra << ',' << p.pgm_margin << ',' << p.sparse_margin;
                    extra << ',' << arm_name(rank_arm(p, p.on_pgm_reject)) << '\n';
                }
            }
        }
        if (!alternatives.empty()) extra.flush();
        decisions.flush();
        const auto blocks = test_blocks(ds, o.horizons, seed);
        std::vector<size_t> order(arms.size());
        std::iota(order.begin(), order.end(), 0);
        std::mt19937_64 rng((o.seed + 2 * (rep / 2)) ^ 0x8ebc6af09c88c6e3ULL);
        std::shuffle(order.begin(), order.end(), rng);
        if (rep % 2) std::reverse(order.begin(), order.end());
        for (size_t slot = 0; slot < order.size(); ++slot) {
            const auto k = order[slot];
            const auto name = arm_name(arms[k]);
            const auto costs = measure_path(ds, arms[k], k, blocks, blocks.size(), false, budget_bytes, o.batch_size);
            if (k == 1 && costs.front().bytes != pgm_bytes)
                throw std::runtime_error("non-repeatable PGM allocation");
            for (size_t j = 0; j < costs.size(); ++j)
                record_candidate(raw, ds, o, rep, j, name, costs[j], slot);
            raw.flush();
            std::cout << "repeat " << rep << " " << name << " through " << o.horizons.back() << std::endl;
        }
    }
}

void run_metadata(const Dataset& ds, const Options& o, const fs::path& stage) {
    const auto model = metadata::load(o.metadata_model);
    std::ofstream out(stage / "metadata.csv");
    out.exceptions(std::ios::failbit | std::ios::badbit);
    out << "dataset,n,seed,repeat,eval_seed,queries,profile,requested,chosen,index_bytes,duplicate,local_bend,"
           "span_skew,decision_ns,setup_ns,read_ns,total_ns,checksum,run_order\n" << std::setprecision(17);
    std::ofstream control;
    if (o.metadata_control) {
        control.exceptions(std::ios::failbit | std::ios::badbit);
        control.open(stage / "control.csv");
        control << "repeat,eval_seed,queries,chosen,setup_ns,read_ns,total_ns,checksum,run_order\n";
    }
    for (size_t rep = 0; rep < o.repeats; ++rep) {
        const uint64_t seed = o.seed + 2 * rep + 1;
        std::vector<metadata::Pick> picks;
        std::vector<uint64_t> fees;
        for (auto horizon : o.horizons) {
            auto start = Clock::now();
            auto pick = metadata::choose(ds.keys, horizon, model);
            const auto fee = ns_since(start);
            picks.push_back(pick);
            fees.push_back(fee);
        }
        const auto blocks = test_blocks(ds, o.horizons, seed);
        std::vector<Trajectory> paths;
        for (size_t k = 0; k < candidates.size(); ++k) paths.push_back({k, true});
        if (o.metadata_control) {
            paths.push_back({*o.metadata_control, false});
            // Paired repeats use opposite orders, balancing each candidate against
            // the fixed control. The order depends on neither timings nor test keys.
            std::mt19937_64 order_rng((o.seed + 2 * (rep / 2)) ^ 0x3d2484be91f65a07ULL);
            std::shuffle(paths.begin(), paths.end(), order_rng);
            if (rep % 2) std::reverse(paths.begin(), paths.end());
        }
        for (size_t slot = 0; slot < paths.size(); ++slot) {
            const auto path = paths[slot];
            const size_t k = path.candidate;
            size_t limit = picks.size();
            if (path.selector)
                while (limit && picks[limit - 1].candidate != k) --limit;
            if (!limit) continue;
            const auto costs = measure_path(ds, candidates[k], k, blocks, limit, path.selector);
            if (!path.selector && costs.front().bytes > budget_bytes)
                throw std::runtime_error("fixed metadata control exceeds index budget");
            for (size_t j = 0; j < limit; ++j) {
                const auto& [deployed, bytes, setup, read, checksum, statements] = costs[j];
                if (!path.selector) {
                    control << rep << ',' << seed << ',' << o.horizons[j] << ',' << names[k] << ',' << setup
                            << ',' << read << ',' << setup + read << ',' << checksum << ',' << slot << '\n';
                    continue;
                }
                const auto& p = picks[j];
                if (p.candidate != k) continue;
                out << study::csv_field(ds.name) << ',' << ds.size() << ',' << o.seed << ',' << rep << ',' << seed
                    << ',' << o.horizons[j] << ',' << study::csv_field(model[p.profile].name)
                    << ',' << names[k] << ',' << names[deployed] << ',' << bytes
                    << ',' << p.stats.duplicate << ',' << p.stats.local_bend << ',' << p.stats.span_skew
                    << ',' << fees[j] << ',' << setup << ',' << read << ',' << fees[j]+setup+read << ',' << checksum
                    << ',' << slot << '\n';
            }
            out.flush();
            if (!path.selector) control.flush();
            std::cout << (path.selector ? "metadata" : "control") << " repeat " << rep + 1 << '/' << o.repeats << ' ' << names[costs.back().deployed]
                      << " through " << o.horizons[limit - 1] << std::endl;
        }
    }
}

// Both frozen estimators see only the snapshot and the declared lifetime. A shared
// choice receives exactly the same measured build and reads under every policy.
void compare_metadata(const Dataset& ds, const Options& o, const fs::path& stage) {
    const std::array models{metadata::load(o.previous_model), metadata::load(o.metadata_model)};
    const std::array<const char*, 3> policies{"previous", "corrected", "fixed"};
    struct Decision { size_t candidate; std::string profile; uint64_t fee; };
    const auto fixed = o.metadata_control.value();
    auto raw = candidate_file(stage);
    std::ofstream out(stage / "comparison.csv");
    out.exceptions(std::ios::failbit | std::ios::badbit);
    out << "dataset,n,seed,repeat,eval_seed,queries,policy,profile,requested,chosen,index_bytes,decision_ns,"
           "setup_ns,read_ns,total_ns,checksum,run_order\n";
    for (size_t rep = 0; rep < o.repeats; ++rep) {
        const auto seed = o.seed + 2 * rep + 1;
        std::vector<std::array<Decision, 3>> decisions(o.horizons.size());
        for (size_t j = 0; j < o.horizons.size(); ++j) {
            for (size_t i = 0; i < models.size(); ++i) {
                const size_t m = (rep + j + i) % models.size();
                const auto start = Clock::now();
                const auto pick = metadata::choose(ds.keys, o.horizons[j], models[m]);
                const auto fee = ns_since(start);
                decisions[j][m] = {pick.candidate, models[m][pick.profile].name, fee};
            }
            decisions[j][2] = {fixed, "", 0};
        }
        const auto blocks = test_blocks(ds, o.horizons, seed);
        const auto order = balanced_order(o.seed ^ 0x8ebc6af09c88c6e3ULL, rep);
        for (size_t slot = 0; slot < order.size(); ++slot) {
            const auto k = order[slot];
            auto costs = measure_path(ds, candidates[k], k, blocks, blocks.size());
            for (size_t j = 0; j < costs.size(); ++j)
                record_candidate(raw, ds, o, rep, j, names[k], costs[j], slot);
            if (costs.front().bytes > budget_bytes) {
                if (k == fixed) throw std::runtime_error("fixed metadata control exceeds index budget");
                costs = measure_path(ds, candidates[k], k, blocks, blocks.size(), true);
            }
            for (size_t j = 0; j < costs.size(); ++j) {
                const auto& [deployed, bytes, setup, read, checksum, statements] = costs[j];
                for (size_t m = 0; m < policies.size(); ++m) {
                    const auto& choice = decisions[j][m];
                    if (choice.candidate != k) continue;
                    out << study::csv_field(ds.name) << ',' << ds.size() << ',' << o.seed << ',' << rep
                        << ',' << seed << ',' << o.horizons[j] << ',' << policies[m] << ','
                        << study::csv_field(choice.profile) << ',' << names[k] << ',' << names[deployed]
                        << ',' << bytes << ',' << choice.fee << ',' << setup << ',' << read << ','
                        << setup + read + choice.fee << ',' << checksum << ',' << slot << '\n';
                }
            }
            out.flush();
            std::cout << "comparison repeat " << rep + 1 << '/' << o.repeats << ' ' << names[k]
                      << " through " << o.horizons.back() << std::endl;
        }
    }
}

void run(const Options& o, const fs::path& client_directory) {
    const auto stage = fs::path(o.output.string() + ".partial");
    if (fs::exists(o.output) || fs::exists(stage)) throw std::runtime_error("choose a fresh --output-dir");
    study::Options input;
    input.n = o.rows;
    input.source = o.source;
    if (!client_directory.empty() && o.source != "dense" && o.source != "skew")
        input.source = (client_directory / o.source).string();
    auto ds = o.center_unsigned ? Dataset::load_sosd_binary(input.source, input.n, true, true)
                               : study::dataset(input);
    if (input.source != o.source) ds->name = o.source;
    if (!ds->size() || ds->keys.size() != ds->values.size()) throw std::invalid_argument("empty or invalid dataset");
    DatasetRegistry::register_dataset("reuse", ds);
    if (!stage.parent_path().empty()) fs::create_directories(stage.parent_path());
    if (!fs::create_directory(stage)) throw std::runtime_error("could not reserve partial output");
    if (o.record_key_stats) {
        auto s = metadata::describe(ds->keys);
        std::ofstream stats(stage / "key_stats.csv");
        stats.exceptions(std::ios::failbit | std::ios::badbit);
        stats << "duplicate,local_bend,span_skew\n" << std::setprecision(17)
              << s.duplicate << ',' << s.local_bend << ',' << s.span_skew << '\n';
    }
    if (!o.metadata_model.empty() || !o.rank_model.empty()) {
        if (o.budget_sweep) sweep_budgets(*ds, o, stage);
        else if (o.online) run_online(*ds, o, stage);
        else if (!o.rank_model.empty()) run_rank(*ds, o, stage);
        else if (o.previous_model.empty()) run_metadata(*ds, o, stage);
        else compare_metadata(*ds, o, stage);
        fs::rename(stage, o.output);
        return;
    }
    std::ofstream probes(stage / "calibration.csv"), trials(stage / "trials.csv");
    probes.exceptions(std::ios::failbit | std::ios::badbit);
    trials.exceptions(std::ios::failbit | std::ios::badbit);
    probes << "dataset,n,seed,repeat,cal_seed,cal_queries,cal_order,candidate,index_bytes,setup_ns,read_ns,"
              "checksum,calibration_ns\n";
    trials << "dataset,n,seed,repeat,eval_seed,queries,arm,chosen,index_bytes,setup_ns,read_ns,calibration_ns,"
              "selection_ns,total_ns,checksum,run_order\n";
    std::cout << engine_version() << ", " << ds->name << ", " << ds->size() << " keys" << std::endl;
    for (size_t rep = 0; rep < o.repeats; ++rep) run_trial(*ds, o, rep, probes, trials);
    probes.close();
    trials.close();
    fs::rename(stage, o.output);
}
} // namespace
void run_cli(int argc, char** argv, const fs::path& client_directory) {
    run(options(argc, argv), client_directory);
}
} // namespace reuse

#ifndef PGM_REUSE_BACKEND
int main(int argc, char** argv) {
    try { reuse::run_cli(argc, argv); }
    catch (const std::exception& e) { std::cerr << e.what() << '\n'; return 1; }
}
#endif
