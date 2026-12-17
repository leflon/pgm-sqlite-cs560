#pragma once

#include "strategies.hpp"


namespace radix {

// Preserve signed order and distances without signed subtraction overflow.
inline uint64_t ordered(int64_t key) {
    return static_cast<uint64_t>(key) ^ (uint64_t{1} << 63);
}

// The default tables store a 32-bit end sentinel. The sensitivity test
// derives RBS's final offset from the array length instead.
inline unsigned prefix_bits(size_t table_bytes, bool store_end = true) {
    const auto slots = table_bytes / sizeof(uint32_t);
    if (slots < 3 || slots > UINT32_MAX) throw std::invalid_argument("invalid radix table budget");
    unsigned bits = 0;
    while ((uint64_t{1} << (bits + 1)) + store_end <= slots) ++bits;
    return bits;
}

inline unsigned shift_bits(uint64_t span, unsigned bits) {
    unsigned shift = 0;
    while ((span >> shift) >= (uint64_t{1} << bits)) ++shift;
    return shift;
}

// The same layout is used for sampling, calibration and all three adapters.
constexpr unsigned min_bits = 9, max_bits = 14;
inline size_t compact_bytes(size_t bits) {
    if (bits < min_bits || bits > max_bits) throw std::invalid_argument("RBS expects 9..14 prefix bits");
    return (size_t{1} << bits) * sizeof(uint32_t);
}

inline unsigned budget_bits(size_t cap) {
    if (cap < compact_bytes(min_bits)) return 0;
    return prefix_bits(std::min(cap, compact_bytes(max_bits)), false);
}

template<bool store_end>
class BinaryIndex final : public SearchStrategy {
public:
    BinaryIndex(const int64_t* keys, size_t n, size_t budget)
        : keys_(keys), n_(n), bits_(prefix_bits(budget, store_end)) {
        if (n > UINT32_MAX) throw std::length_error("RBS needs 32-bit offsets");
        const auto start = std::chrono::steady_clock::now();
        if (n && keys[0] != keys[n - 1]) {
            min_ = ordered(keys[0]);
            const auto span = ordered(keys[n - 1]) - min_;
            shift_ = shift_bits(span, bits_);
            offsets_.resize((size_t{1} << bits_) + store_end);
            // offsets_[p] is the first rank with prefix >= p. Empty buckets
            // have equal endpoints and already give the insertion rank.
            size_t next = 0;
            for (size_t i = 0; i < n; ++i) {
                const auto p = prefix(keys[i]);
                while (next <= p) offsets_[next++] = static_cast<uint32_t>(i);
            }
            std::fill(offsets_.begin() + next, offsets_.end(), static_cast<uint32_t>(n));
        }
        build_time_ns_ = std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - start).count();
    }

    size_t find_first_ge(int64_t key) const override {
        if (!n_ || key <= keys_[0]) return 0;
        if (key > keys_[n_ - 1]) return n_;
        const auto p = prefix(key);
        const auto end = !store_end && p + 1 == offsets_.size() ? n_ : offsets_[p + 1];
        return std::lower_bound(keys_ + offsets_[p], keys_ + end, key) - keys_;
    }
    size_t index_size_bytes() const override { return offsets_.capacity() * sizeof(uint32_t); }
    std::string name() const override {
        return (store_end ? "rbs_b" : "rbs_implicit_b") + std::to_string(bits_);
    }

private:
    size_t prefix(int64_t key) const { return (ordered(key) - min_) >> shift_; }
    const int64_t* keys_;
    size_t n_;
    unsigned bits_, shift_ = 0;
    uint64_t min_ = 0;
    std::vector<uint32_t> offsets_;
};

using CompactRBS = BinaryIndex<false>;

}  // namespace radix
