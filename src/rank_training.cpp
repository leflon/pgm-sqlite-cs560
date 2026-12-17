// Offline calibration for the common in-memory lookup code. No evaluation
// snapshot, DB cost table or SQL timings are used to generate these labels.
#include "rank_features.hpp"
#include "strategies.hpp"
#include "study.hpp"

#include <iomanip>
#include <iostream>
#include <numeric>
#include <charconv>

namespace {
constexpr uint64_t training_seed = 712300;

// Four original trends plus four clustered families in the RBS calibration.
// Each family has four gap dispersions and three duplicate rates.
Dataset generate(size_t id, size_t rows) {
    const size_t shape = id / 12;
    const double sigma = std::array<double,4>{0.12, 0.75, 1.24, 1.65}[(id/3)%4];
    const double dup = std::array<double,3>{0, 0.015, 0.30}[id%3];
    std::mt19937_64 rng(training_seed + id);
    std::normal_distribution<double> noise;
    std::bernoulli_distribution duplicate(dup);
    const size_t cluster = shape >= 6 ? (size_t{1} << (9 + 2*((id/3)%4) + shape-6)) + 37 : 0;
    Dataset ds;
    ds.keys.reserve(rows);
    ds.values.reserve(rows);
    int64_t key = 0;
    for (size_t i = 0; i < rows; ++i) {
        const double t = static_cast<double>(i) / rows;
        double trend = 0;
        if (shape == 1) trend = 5.0 * t;
        if (shape == 2) trend = 0.35 * std::sin(6.283185307179586 * i / 11597.0);
        if (shape == 3) trend = 3.0 * t + (i / 3479 % 2 ? 0.35 : -0.35);
        // Vary cluster granularity to sample more than two collision regimes.
        if (shape == 4 && i && i % 4093 == 0) key += int64_t{1} << 32;
        if (shape == 5 && i && i % 49157 == 0) key += int64_t{1} << 36;
        if (cluster && i && i % cluster == 0) key += int64_t{1} << (shape == 6 ? 27 : 35);
        if (!duplicate(rng))
            key += 1 + static_cast<int64_t>(1024.0 * std::exp(std::min(20.0, trend + sigma * noise(rng))));
        ds.keys.push_back(key);
        ds.values.push_back(i);
    }
    return ds;
}

std::unique_ptr<SearchStrategy> build(const Dataset& ds, size_t arm) {
    const auto* keys = ds.keys.data();
    if (!arm) return std::make_unique<BinarySearchStrategy>(keys, ds.size());
    if (arm == 1) return std::make_unique<PGMStrategy<64>>(keys, ds.size());
    return std::make_unique<SparseIndexStrategy>(keys, ds.size(), rank_cost::training_strides(ds.size())[arm-2]);
}

template<bool rbs>
void train(std::ostream& output, size_t queries, size_t rows) {
    const auto strides = rank_cost::training_strides(rows);
    constexpr size_t arms = rbs ? 2 + radix::max_bits - radix::min_bits : 2 + rank_cost::strides.size();
    output << "rows,profile,repeat,seed,slot,queries,arm,setup_ns,read_ns,index_bytes,checksum,"
           << (rbs ? "collision_1,collision_4,collision_16\n" :
              "duplicate,local_bend,span_skew,p50_1,p90_1,over_1,p50_2,p90_2,over_2,p50_4,p90_4,over_4\n")
           << std::setprecision(17);
    std::mt19937_64 order_rng(training_seed);
    std::array<size_t, rbs ? 96 : 48> ids{};
    std::iota(ids.begin(), ids.end(), 0);
    std::shuffle(ids.begin(), ids.end(), order_rng);
    for (auto id : ids) {
        const auto ds = generate(id, rows);
        rank_cost::Features features{};
        std::array<rank_cost::Collisions, arms> collisions{};
        if constexpr (rbs) {
            for (size_t i = 1; i < arms; ++i)
                collisions[i] = rank_cost::collisions(ds.keys, radix::min_bits + i - 1);
        } else features = rank_cost::describe(ds.keys);
        std::array<size_t,arms> order{};
        std::iota(order.begin(), order.end(), 0);
        std::shuffle(order.begin(), order.end(), order_rng);
        for (size_t rep = 0; rep < arms; ++rep) {
            const auto seed = training_seed + 1000 + rep;
            const auto points = make_point_workload(ds, queries, seed);
            uint64_t reference = 0;
            for (size_t slot = 0; slot < arms; ++slot) {
                // Each candidate occupies each timing slot once.
                const auto arm = order[(slot + rep) % arms];
                const unsigned bits = arm ? radix::min_bits + arm - 1 : 0;
                auto start = study::Clock::now();
                std::unique_ptr<SearchStrategy> index;
                if (rbs && arm) index = std::make_unique<radix::CompactRBS>(
                    ds.keys.data(), ds.size(), radix::compact_bytes(bits));
                else index = build(ds, arm);
                const auto setup = study::ns_since(start);
                uint64_t sum = 0;
                start = study::Clock::now();
                for (const auto& p : points) {
                    const auto pos = index->seek_lower_bound(p.a);
                    if (pos >= ds.size() || ds.keys[pos] != p.a) throw std::runtime_error("training seek failed");
                    sum += ds.values[pos] + 1;
                }
                const auto read = study::ns_since(start);
                if (slot && reference != sum) throw std::runtime_error("training results differ");
                reference = sum;
                output << rows << ',' << id << ',' << rep << ',' << seed << ',' << slot << ',' << queries << ','
                       << (arm == 0 ? "binary" : rbs ? "rbs" + std::to_string(bits) : arm == 1 ? "pgm64" :
                           "sparse" + std::to_string(strides[arm-2]))
                       << ',' << setup << ',' << read << ',' << index->index_size_bytes() << ',' << sum;
                if constexpr (rbs) {
                    for (double v : collisions[arm]) output << ',' << v;
                } else for (double v : features) output << ',' << v;
                output << '\n';
            }
        }
        output.flush();
        std::cout << "calibrated profile " << id << std::endl;
    }
}
}  // namespace

int main(int argc, char** argv) {
    try {
        size_t rows = 1'000'000;
        bool rbs = false;
        const char* usage = "usage: rank_training [--rbs] [--rows N] <fresh-output.csv>";
        for (int i = 1; i < argc - 1; ++i) {
            const std::string arg = argv[i];
            if (arg == "--rbs") rbs = true;
            else if (arg == "--rows" && i + 1 < argc - 1) {
                const std::string n = argv[++i];
                auto v = std::from_chars(n.data(), n.data()+n.size(), rows);
                if (v.ec != std::errc{} || v.ptr != n.data()+n.size() || rows < 8192 || rows > UINT32_MAX)
                    throw std::invalid_argument("training rows must be between 8192 and UINT32_MAX");
            } else throw std::invalid_argument(usage);
        }
        if (argc < 2 || std::string(argv[argc-1]).find("--") == 0 || std::filesystem::exists(argv[argc-1]))
            throw std::invalid_argument(usage);
        std::ofstream out(argv[argc-1]);
        out.exceptions(std::ios::failbit | std::ios::badbit);
        if (rbs) train<true>(out, 65536, rows);
        else train<false>(out, 65536, rows);
        out.close();
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
