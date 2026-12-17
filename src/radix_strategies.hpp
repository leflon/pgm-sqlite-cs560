#pragma once

#include "radix_binary.hpp"
#include <rs/builder.h>

namespace radix {

#ifdef PGM_RBS_IMPLICIT_END
using RadixBinarySearch = CompactRBS;
#else
using RadixBinarySearch = BinaryIndex<true>;
#endif

template<size_t Error>
class RadixSpline final : public SearchStrategy {
public:
    RadixSpline(const int64_t* keys, size_t n, size_t budget)
        : keys_(keys), n_(n), bits_(prefix_bits(budget / 2)) {
        if (n > UINT32_MAX) throw std::length_error("RS needs 32-bit offsets");
        const auto start = std::chrono::steady_clock::now();
        if (n && keys[0] != keys[n - 1]) {
            rs::Builder<uint64_t> builder(ordered(keys[0]), ordered(keys[n - 1]), bits_, Error);
            for (size_t i = 0; i < n; ++i) builder.AddKey(ordered(keys[i]));
            spline_ = builder.Finalize();
        }
        build_time_ns_ = std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - start).count();
    }

    size_t find_first_ge(int64_t key) const override {
        if (!n_ || key <= keys_[0]) return 0;
        if (key > keys_[n_ - 1]) return n_;
        auto bounds = spline_.GetSearchBound(ordered(key));
        const auto lo = keys_ + bounds.begin;
        const auto hi = keys_ + bounds.end;
        const auto pos = std::lower_bound(lo, hi, key);
        // The library approximates positions of distinct keys. A long duplicate
        // run (especially at max_key) or a missing key can cross a window edge.
        if (pos == lo && lo != keys_ && lo[-1] >= key)
            return std::lower_bound(keys_, lo, key) - keys_;
        if (pos == hi && hi != keys_ + n_ && *hi < key)
            return std::lower_bound(hi, keys_ + n_, key) - keys_;
        return pos - keys_;
    }
    size_t index_size_bytes() const override { return spline_.RetainedBytes(); }
    std::string name() const override {
        return "rs_b" + std::to_string(bits_) + "_e" + std::to_string(Error);
    }

private:
    const int64_t* keys_;
    size_t n_;
    unsigned bits_;
    rs::RadixSpline<uint64_t> spline_{};
};

} // namespace radix
