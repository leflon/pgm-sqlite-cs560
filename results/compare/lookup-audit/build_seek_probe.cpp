#include "workload.hpp"
#include "strategies.hpp"

#include <chrono>
#include <fstream>
#include <iostream>
#include <memory>

using Clock = std::chrono::steady_clock;
uint64_t ns(Clock::duration duration) {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(duration).count();
}

__declspec(noinline) uint64_t sum_ranks(const SearchStrategy &index, const std::vector<Query> &queries) {
    uint64_t sum = 0;
    for (auto &q : queries) sum += index.find_first_ge(q.a);
    return sum;
}

void measure(std::ostream &out, const std::string &name, const std::string &file) {
    auto data = Dataset::load_sosd_binary(file, 1'000'000, true);
    BinarySearchStrategy reference(data->keys.data(), data->size());
    for (unsigned count : {400'000U, 1'000'000U, 2'000'000U}) {
        for (unsigned rep = 0; rep < 7; ++rep) {
            const unsigned seed = 562 + 4 * rep;
            auto queries = make_point_workload(*data, count, seed);
            std::mt19937_64 shuffle(seed);
            std::shuffle(queries.begin(), queries.end(), shuffle);
            const uint64_t expected = sum_ranks(reference, queries);
            // A distinct deterministic stream warms the common keys the same
            // way before either strategy. It never constructs a PGM model.
            const auto warm = make_point_workload(*data, 65'536, seed + 17);
            const auto expected_warm = sum_ranks(reference, warm);
            for (unsigned block = 0; block < 2; ++block) {
                for (unsigned slot = 0; slot < 2; ++slot) {
                    bool use_pgm = (rep + block + slot) % 2 != 0;
                    if (sum_ranks(reference, warm) != expected_warm) throw std::runtime_error("warmup mismatch");
                    const auto start = Clock::now();
                    std::unique_ptr<SearchStrategy> index;
                    if (use_pgm) index = std::make_unique<PGMStrategy<64>>(data->keys.data(), data->size());
                    else index = std::make_unique<BinarySearchStrategy>(data->keys.data(), data->size());
                    const auto ready = Clock::now();
                    const auto actual = sum_ranks(*index, queries);
                    const auto end = Clock::now();
                    if (actual != expected) throw std::runtime_error("timed rank checksum mismatch");
                    out << name << ',' << data->size() << ',' << count << ',' << seed << ','
                        << block << ',' << slot << ',' << index->name() << ',' << ns(ready - start)
                        << ',' << ns(end - ready) << ',' << ns(end - start) << ',' << actual << '\n';
                }
            }
        }
    }
}

int main(int argc, char **argv) {
    if (argc != 2) return 1;
    std::ofstream out(argv[1]);
    out.exceptions(std::ios_base::badbit | std::ios_base::failbit);
    out << "dataset,n,point_queries,seed,block,slot,index,setup_ns,seek_ns,total_ns,rank_checksum\n";
    measure(out, "facebook", "data/fb_200M_uint64");
    measure(out, "wikipedia", "data/wiki_ts_200M_uint64");
}
