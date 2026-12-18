#include "workload.hpp"
#include "strategies.hpp"

#include <array>
#include <chrono>
#include <fstream>
#include <iostream>
#include <string>

using Clock = std::chrono::steady_clock;

// The same virtual dispatch as ScanSource::index->find_first_ge.
// Add the returned rank to the checksum and verify it outside the timed block.
__declspec(noinline) uint64_t lookup_batch(const SearchStrategy &index, const std::vector<Query> &queries) {
    uint64_t sum = 0;
    for (const auto &q : queries) sum += index.find_first_ge(q.a);
    return sum;
}

void measure(std::ostream &out, const char *name, const char *file) {
    auto data = Dataset::load_sosd_binary(file, 1000000, true);
    BinarySearchStrategy binary(data->keys.data(), data->size());
    PGMStrategy<64> pgm(data->keys.data(), data->size());
    for (auto count : {100000U, 400000U}) {
        for (unsigned rep = 0; rep != 7; ++rep) {
            const unsigned seed = 562 + rep * 4;
            auto queries = make_point_workload(*data, count, seed);
            std::mt19937_64 shuffle(seed);
            std::shuffle(queries.begin(), queries.end(), shuffle);

            uint64_t rank_sum = 0, sql_sum = 0;
            for (auto &q : queries) {
                const size_t rank = binary.find_first_ge(q.a);
                if (rank != pgm.find_first_ge(q.a) || rank >= data->size() ||
                    data->keys[rank] != q.a || (rank && data->keys[rank-1] == q.a)) {
                    throw std::runtime_error("invalid lower_bound for a sampled key");
                }
                rank_sum += rank;
                for (auto i = rank; i < data->size() && data->keys[i] == q.a; ++i) {
                    sql_sum += uint64_t(data->values[i]) + 1;
                }
            }
            // Both candidates run first and second once per seed. Warm each
            // with exactly the measured sequence immediately before timing.
            for (unsigned block = 0; block < 2; ++block) {
                for (unsigned slot = 0; slot < 2; ++slot) {
                    const bool use_pgm = (rep + block + slot) % 2 != 0;
                    const SearchStrategy &index = use_pgm ? static_cast<const SearchStrategy &>(pgm) : binary;
                    if (lookup_batch(index, queries) != rank_sum) throw std::runtime_error("warmup mismatch");
                    const auto start = Clock::now();
                    const uint64_t got = lookup_batch(index, queries);
                    const auto stop = Clock::now();
                    if (got != rank_sum) throw std::runtime_error("timed rank checksum mismatch");
                    out << name << ',' << data->size() << ',' << count << ',' << seed << ','
                        << block << ',' << slot << ',' << index.name() << ','
                        << std::chrono::duration_cast<std::chrono::nanoseconds>(stop-start).count()
                        << ',' << got << ',' << sql_sum << '\n';
                }
            }
        }
    }
}

int main(int argc, char **argv) {
    if (argc != 2) return 1;
    std::ofstream out(argv[1]);
    out.exceptions(std::ios_base::badbit | std::ios_base::failbit);
    out << "dataset,n,point_queries,seed,block,slot,index,seek_total_ns,rank_checksum,sql_checksum\n";
    measure(out, "facebook", "data/fb_200M_uint64");
    measure(out, "wikipedia", "data/wiki_ts_200M_uint64");
}
