#include "radix_strategies.hpp"
#include "workload.hpp"

#include <array>
#include <iostream>
#include <random>

namespace {
using Clock = std::chrono::steady_clock;
using Keys = std::vector<int64_t>;
constexpr size_t rows = 1'000'000;
constexpr std::array<size_t, 5> budgets_kib{4, 8, 16, 32, 64};
struct Source { const char* name; const char* path; bool center; };
constexpr std::array<Source, 4> sources{{
    {"facebook", "data/fb_200M_uint64", false},
    {"wikipedia", "data/wiki_ts_200M_uint64", false},
    {"books", "data/books_1M_uint64", true},
    {"osm_cellids", "data/osm_cellids_1M_uint64", true}
}};

std::shared_ptr<Dataset> load(const Source& src) {
    auto ds = Dataset::load_sosd_binary(src.path, rows, true, src.center);
    if (ds->size() != rows) throw std::runtime_error("expected 1M rows");
    return ds;
}

enum class Method { Binary, Sparse, PGM, RBS, RS };
constexpr std::array<Method, 5> methods{
    Method::Binary, Method::Sparse, Method::PGM, Method::RBS, Method::RS};

std::unique_ptr<SearchStrategy> build(Method m, const Keys& keys, size_t budget) {
    const auto data = keys.data();
    const auto n = keys.size();
    const size_t slots = budget / sizeof(int64_t);
    switch (m) {
        case Method::Binary: return std::make_unique<BinarySearchStrategy>(data, n);
        case Method::Sparse: return std::make_unique<SparseIndexStrategy>(
            data, n, std::max<size_t>(1, (n + slots - 1) / slots));
        case Method::PGM: return std::make_unique<PGMStrategy<64>>(data, n);
        case Method::RBS: return std::make_unique<radix::RadixBinarySearch>(data, n, budget);
        case Method::RS: return std::make_unique<radix::RadixSpline<64>>(data, n, budget);
    }
    throw std::invalid_argument("unknown method");
}

void check_rank(const SearchStrategy& idx, int64_t key, size_t expected) {
    const size_t actual = idx.seek_lower_bound(key);
    if (actual != expected)
        throw std::runtime_error(idx.name() + " key " + std::to_string(key) +
            ": expected " + std::to_string(expected) + ", got " + std::to_string(actual));
}

void self_test() {
    // The two radix methods can also accept INT64_MAX, which PGM reserves.
    std::vector<Keys> cases{{}, {7}, Keys(2000, -8),
        {INT64_MIN, INT64_MIN, -2, 0, 1, INT64_MAX},
        {INT64_MIN, INT64_MIN + (int64_t{1} << 42), 0}};
    Keys runs{-100};
    for (int key : {-20, 5, 100}) runs.insert(runs.end(), 2500, key);
    cases.push_back(std::move(runs));
    std::mt19937_64 rng(56101);
    Keys skew;
    for (int i = 0; i < 20000; ++i)
        skew.push_back(i % 7 ? int64_t(rng() % 1000) - 500 : int64_t(rng() >> 1));
    std::sort(skew.begin(), skew.end());
    cases.push_back(std::move(skew));
    for (const auto& keys : cases) {
        for (auto kib : budgets_kib) {
            for (auto method : {Method::RBS, Method::RS}) {
                const auto idx = build(method, keys, kib * 1024);
                auto probe = [&](int64_t key) {
                    check_rank(*idx, key, std::lower_bound(keys.begin(), keys.end(), key) - keys.begin());
                };
                probe(INT64_MIN);
                probe(INT64_MAX);
                for (int key = -520; key <= 520; ++key) probe(key);
                for (auto key : keys) {
                    probe(key);
                    if (key > INT64_MIN) probe(key - 1);
                    if (key < INT64_MAX) probe(key + 1);
                }
                if (method == Method::RBS && idx->index_size_bytes() > kib * 1024)
                    throw std::runtime_error("RBS exceeded budget");
            }
        }
    }
    std::cout << "RBS and RS lower_bound tests passed\n";
}

void check_all() {
    std::cout << "dataset,budget_kib,method,bytes,fits,rows_checked\n";
    for (const auto& src : sources) {
        const auto ds = load(src);
        const auto& keys = ds->keys;
        for (auto kib : budgets_kib) {
            for (auto method : methods) {
                const auto idx = build(method, keys, kib * 1024);
                for (size_t i = 0, first = 0; i < keys.size(); ++i) {
                    if (!i || keys[i] != keys[i - 1]) first = i;
                    check_rank(*idx, keys[i], first);
                    if (i % 4096 == 0 && keys[i] < INT64_MAX) {
                        const auto key = keys[i] + 1;
                        check_rank(*idx, key, std::lower_bound(keys.begin(), keys.end(), key) - keys.begin());
                    }
                }
                const auto bytes = idx->index_size_bytes();
                std::cout << src.name << ',' << kib << ',' << idx->name() << ',' << bytes
                          << ',' << (bytes <= kib * 1024) << ',' << keys.size() << std::endl;
            }
        }
    }
}

uint64_t run(const SearchStrategy& idx, const std::vector<Query>& queries, size_t count) {
    uint64_t sum = 0;
    for (size_t i = 0; i < count; ++i) sum += idx.seek_lower_bound(queries[i].a);
    return sum;
}

void benchmark(size_t kib, size_t count) {
    std::array<std::shared_ptr<Dataset>, sources.size()> datasets;
    for (size_t i = 0; i < sources.size(); ++i) datasets[i] = load(sources[i]);
    std::cout << "dataset,budget_kib,rep,seed,slot,method,bytes,fits,build_ns,seek_ns,queries,checksum\n";
    std::mt19937_64 rng(56101);
    auto rotation = methods;
    std::shuffle(rotation.begin(), rotation.end(), rng);
    std::array<size_t, 4> order{0, 1, 2, 3};
    for (size_t rep = 0; rep < 2 * methods.size(); ++rep) {
        const auto seed = 93201 + 2 * rep;
        std::shuffle(order.begin(), order.end(), rng);
        auto sequence = rotation;
        std::rotate(sequence.begin(), sequence.begin() + rep / 2, sequence.end());
        if (rep % 2) std::reverse(sequence.begin(), sequence.end());
        for (auto d : order) {
            const auto& ds = *datasets[d];
            const auto queries = make_point_workload(ds, count, seed);
            uint64_t checksum = 0;
            bool have_sum = false;
            for (size_t slot = 0; slot < sequence.size(); ++slot) {
                auto start = Clock::now();
                const auto idx = build(sequence[slot], ds.keys, kib * 1024);
                const auto setup = std::chrono::duration_cast<std::chrono::nanoseconds>(
                    Clock::now() - start).count();
                const auto bytes = idx->index_size_bytes();
                const bool fits = bytes <= kib * 1024;
                std::cout << sources[d].name << ',' << kib << ',' << rep << ',' << seed << ','
                          << slot << ',' << idx->name() << ',' << bytes << ',' << fits << ',' << setup;
                if (!fits) {
                    std::cout << ",,0,\n";
                    continue;
                }
                volatile auto warm = run(*idx, queries, std::min<size_t>(16384, count));
                (void)warm;
                start = Clock::now();
                const auto sum = run(*idx, queries, count);
                const auto seek = std::chrono::duration_cast<std::chrono::nanoseconds>(
                    Clock::now() - start).count();
                if (have_sum && checksum != sum) throw std::runtime_error("rank checksum mismatch");
                have_sum = true;
                checksum = sum;
                std::cout << ',' << seek << ',' << count << ',' << sum << std::endl;
            }
        }
    }
}
} // namespace

int main(int argc, char** argv) try {
    const std::string mode = argc > 1 ? argv[1] : "";
    if (mode == "--self-test" && argc == 2) {
        self_test();
    } else if (mode == "--check" && argc == 2) {
        check_all();
    } else if (mode == "--bench" && (argc == 3 || argc == 4)) {
        const auto kib = std::stoull(argv[2]);
        const auto count = argc == 4 ? std::stoull(argv[3]) : 4'000'000;
        if (std::find(budgets_kib.begin(), budgets_kib.end(), kib) == budgets_kib.end() ||
            !count || count > UINT32_MAX) throw std::invalid_argument("invalid budget or count");
        benchmark(kib, count);
    } else {
        std::cerr << "radix_study --self-test | --check | --bench {4|8|16|32|64} [queries]\n";
        return 2;
    }
    return 0;
} catch (const std::exception& e) {
    std::cerr << e.what() << '\n';
    return 1;
}
