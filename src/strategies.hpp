#pragma once

#include <algorithm>
#include <cassert>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <limits>
#include <memory>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#include "pgm/pgm_index.hpp"
#include "stx/btree_map.h"

// Custom allocator that tracks exact byte footprint of in-memory B-tree nodes
template <class T>
class ByteTrackingAllocator {
public:
    using value_type = T;

    uint64_t* total_bytes = nullptr;

    template <class U>
    struct rebind {
        using other = ByteTrackingAllocator<U>;
    };

    explicit ByteTrackingAllocator(uint64_t* counter) noexcept : total_bytes(counter) {}

    template <class U>
    ByteTrackingAllocator(const ByteTrackingAllocator<U>& other) noexcept : total_bytes(other.total_bytes) {}

    value_type* allocate(std::size_t n) {
        if (total_bytes) {
            *total_bytes += n * sizeof(value_type);
        }
        return static_cast<value_type*>(::operator new(n * sizeof(value_type)));
    }

    void deallocate(value_type* p, std::size_t n) noexcept {
        if (total_bytes) {
            *total_bytes -= n * sizeof(value_type);
        }
        ::operator delete(p);
    }

    template <class U>
    void destroy(U* p) noexcept {
        p->~U();
    }

    bool operator==(const ByteTrackingAllocator& other) const noexcept {
        return total_bytes == other.total_bytes;
    }
    bool operator!=(const ByteTrackingAllocator& other) const noexcept {
        return total_bytes != other.total_bytes;
    }
};

#ifdef PGM_PROFILE_SEEKS
struct SeekProfile {
    uint64_t calls = 0;
    uint64_t ns = 0;
};
#endif

/**
 * Abstract search strategy interface shared by all virtual table setups (Setups 0..3).
 *
 * The virtual table engine (xBestIndex, xFilter, xNext, xEof, xColumn) interacts ONLY
 * with this interface, guaranteeing that all virtual-table plumbing is 100% identical
 * across Setups 0, 1, 2, and 3.
 */
class SearchStrategy {
public:
    virtual ~SearchStrategy() = default;

    /**
     * Returns the smallest index i in [0, n) such that keys[i] >= target_key,
     * or n if all keys are strictly less than target_key.
     */
    virtual size_t find_first_ge(int64_t target_key) const = 0;

    // Both SQL adapters enter here once per lower-bound seek. Keep rank estimates separate.
    size_t seek_lower_bound(int64_t key) const {
#ifdef PGM_PROFILE_SEEKS
        const auto start = std::chrono::steady_clock::now();
        const size_t rank = find_first_ge(key);
        const auto elapsed = std::chrono::steady_clock::now() - start;
        seek_profile->ns += std::chrono::duration_cast<std::chrono::nanoseconds>(elapsed).count();
        ++seek_profile->calls;
        return rank;
#else
        return find_first_ge(key);
#endif
    }
#ifdef PGM_PROFILE_SEEKS
    const std::shared_ptr<SeekProfile> seek_profile = std::make_shared<SeekProfile>();
#endif

    // PGM overrides this to return the model prediction without a corrective search.
    virtual size_t estimate_rank(int64_t key) const { return find_first_ge(key); }

    virtual size_t index_size_bytes() const = 0;
    virtual size_t segment_count_level0() const { return 0; }
    virtual size_t total_segments() const { return 0; }
    virtual size_t segment_sizeof() const { return 0; }
    virtual size_t tree_height() const { return 0; }
    virtual uint64_t build_time_ns() const { return build_time_ns_; }
    virtual std::string name() const = 0;

protected:
    uint64_t build_time_ns_ = 0;
};

/**
 * Setup 0: Floor Strategy (Direct arithmetic offset, no search).
 * Valid on dense uniform datasets where key[i] = first_key + i.
 * Isolates pure SQLite virtual table interface overhead (xFilter/xColumn/xNext/xEof).
 */
class FloorStrategy final : public SearchStrategy {
public:
    FloorStrategy(const int64_t* keys, size_t n)
        : n_(n), first_key_(n > 0 ? keys[0] : 0) {
        build_time_ns_ = 0;
    }

    size_t find_first_ge(int64_t target_key) const override {
        if (n_ == 0 || target_key <= first_key_) {
            return 0;
        }
        uint64_t diff = static_cast<uint64_t>(target_key - first_key_);
        return diff < n_ ? static_cast<size_t>(diff) : n_;
    }

    size_t index_size_bytes() const override { return 0; }
    std::string name() const override { return "floor"; }

private:
    size_t n_;
    int64_t first_key_;
};

/**
 * Setup 1: Binary Search Strategy (std::lower_bound over the sorted key array).
 * Isolates virtual table interface cost + literature-standard binary search baseline.
 */
class BinarySearchStrategy final : public SearchStrategy {
public:
    BinarySearchStrategy(const int64_t* keys, size_t n)
        : keys_(keys), n_(n) {
        build_time_ns_ = 0;
    }

    size_t find_first_ge(int64_t target_key) const override {
        const int64_t* it = std::lower_bound(keys_, keys_ + n_, target_key);
        return static_cast<size_t>(it - keys_);
    }

    size_t index_size_bytes() const override { return 0; }
    std::string name() const override { return "binary"; }

private:
    const int64_t* keys_;
    size_t n_;
};

// One high key per fixed-size block; the first matching block also contains
// the first matching row when a run of duplicate keys spans block boundaries.
class SparseIndexStrategy final : public SearchStrategy {
public:
    SparseIndexStrategy(const int64_t* keys, size_t count, size_t stride)
        : keys_(keys), count_(count), stride_(stride) {
        if (!stride_) throw std::invalid_argument("sparse block stride must be positive");
        const auto start = std::chrono::steady_clock::now();
        const size_t blocks = count_ / stride_ + (count_ % stride_ != 0);
        high_keys_.reserve(blocks);
        for (size_t block = 0; block < blocks; ++block) {
            const size_t first = block * stride_;
            const size_t end = first + std::min(stride_, count_ - first);
            high_keys_.push_back(keys_[end - 1]);
        }
        build_time_ns_ = std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - start).count();
    }

    size_t find_first_ge(int64_t key) const override {
        const auto block = std::lower_bound(high_keys_.begin(), high_keys_.end(), key);
        if (block == high_keys_.end()) return count_;
        const size_t first = static_cast<size_t>(block - high_keys_.begin()) * stride_;
        const size_t end = first + std::min(stride_, count_ - first);
        return static_cast<size_t>(std::lower_bound(keys_ + first, keys_ + end, key) - keys_);
    }
    size_t index_size_bytes() const override { return high_keys_.capacity() * sizeof(int64_t); }
    std::string name() const override { return "sparse_stride" + std::to_string(stride_); }

private:
    const int64_t* keys_;
    size_t count_, stride_;
    std::vector<int64_t> high_keys_;
};

/**
 * Setup 2: In-Memory STX B+-Tree Strategy bulk-loaded over the sorted data.
 * It is a B-tree-family comparison behind the shared virtual-table plumbing; its node
 * layout and search implementation differ from SQLite's native B-tree.
 */
class BTreeStrategy final : public SearchStrategy {
public:
    using Alloc = ByteTrackingAllocator<std::pair<int64_t, uint64_t>>;
    using BTree = stx::btree_map<int64_t, uint64_t, std::less<int64_t>,
                                 stx::btree_default_map_traits<int64_t, uint64_t>,
                                 Alloc>;

    struct KeyIndexIterator {
        const int64_t* keys;
        size_t idx;

        std::pair<int64_t, uint64_t> operator*() const {
            return {keys[idx], static_cast<uint64_t>(idx)};
        }
        KeyIndexIterator& operator++() {
            ++idx;
            return *this;
        }
        ptrdiff_t operator-(const KeyIndexIterator& other) const {
            return static_cast<ptrdiff_t>(idx) - static_cast<ptrdiff_t>(other.idx);
        }
        bool operator==(const KeyIndexIterator& other) const {
            return idx == other.idx;
        }
        bool operator!=(const KeyIndexIterator& other) const {
            return idx != other.idx;
        }
    };

    BTreeStrategy(const int64_t* keys, size_t n)
        : n_(n), allocated_bytes_(0), btree_(std::less<int64_t>(), Alloc(&allocated_bytes_)) {
        const auto start = std::chrono::steady_clock::now();
        bool has_duplicates = false;
        for (size_t i = 1; i < n; ++i) {
            if (keys[i] == keys[i - 1]) {
                has_duplicates = true;
                break;
            }
        }
        if (!has_duplicates) {
            btree_.bulk_load(KeyIndexIterator{keys, 0}, KeyIndexIterator{keys, n});
        } else {
            std::vector<std::pair<int64_t, uint64_t>> pairs;
            pairs.reserve(n);
            for (size_t i = 0; i < n; ++i) {
                if (i == 0 || keys[i] != keys[i - 1]) {
                    pairs.emplace_back(keys[i], static_cast<uint64_t>(i));
                }
            }
            btree_.bulk_load(pairs.begin(), pairs.end());
        }
        build_time_ns_ = std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - start).count();
    }

    size_t find_first_ge(int64_t target_key) const override {
        auto it = btree_.lower_bound(target_key);
        if (it == btree_.end()) {
            return n_;
        }
        return static_cast<size_t>(it->second);
    }

    size_t index_size_bytes() const override {
        return static_cast<size_t>(allocated_bytes_);
    }

    std::string name() const override { return "btree"; }

private:
    size_t n_;
    uint64_t allocated_bytes_ = 0;
    BTree btree_;
};

/**
 * Subclass of pgm::PGMIndex exposing protected segment storage details for exact reporting.
 */
template <typename K, size_t Epsilon, size_t EpsilonRecursive = 4, typename Floating = float>
class InspectablePGMIndex : public pgm::PGMIndex<K, Epsilon, EpsilonRecursive, Floating> {
public:
    using Base = pgm::PGMIndex<K, Epsilon, EpsilonRecursive, Floating>;
    using Base::Base;

    // Retained auxiliary buffers, on the same basis as SparseIndexStrategy.
    // The snapshot, inline fields, allocator overhead and build peak are excluded.
    size_t allocated_bytes() const {
        return this->segments.capacity() * sizeof(typename Base::Segment)
             + this->levels_offsets.capacity() * sizeof(size_t);
    }

    size_t total_segments_all_levels() const {
        return this->segments.size();
    }

    size_t segment_struct_size() const {
        return sizeof(typename Base::Segment);
    }
};

/**
 * Setup 3: Static PGM-Index Strategy (pgm::PGMIndex<int64_t, Epsilon, 4, float>).
 * Note: Uses ONLY the static pgm::PGMIndex variant (never DynamicPGMIndex).
 */
template <size_t Epsilon>
class PGMStrategy final : public SearchStrategy {
public:
    PGMStrategy(const int64_t* keys, size_t n)
        : keys_(keys), n_(n) {
        auto t0 = std::chrono::steady_clock::now();
        if (n > 0) {
            pgm_ = InspectablePGMIndex<int64_t, Epsilon, 4, float>(keys, keys + n);
        }
        auto t1 = std::chrono::steady_clock::now();
        build_time_ns_ = static_cast<uint64_t>(
            std::chrono::duration_cast<std::chrono::nanoseconds>(t1 - t0).count());
    }

    size_t find_first_ge(int64_t target_key) const override {
        if (n_ == 0) return 0;
        if (target_key == std::numeric_limits<int64_t>::max()) return n_;
        auto approx = pgm_.search(target_key);
        const int64_t* it = std::lower_bound(keys_ + approx.lo, keys_ + approx.hi, target_key);
        return static_cast<size_t>(it - keys_);
    }

    size_t estimate_rank(int64_t key) const override {
        if (n_ == 0 || key <= keys_[0]) return 0;
        if (key > keys_[n_ - 1]) return n_;
        return std::min(n_, pgm_.search(key).pos);
    }

    size_t index_size_bytes() const override {
        return pgm_.allocated_bytes();
    }

    size_t segment_count_level0() const override {
        return pgm_.segments_count();
    }

    size_t total_segments() const override {
        return pgm_.total_segments_all_levels();
    }

    size_t segment_sizeof() const override {
        return pgm_.segment_struct_size();
    }

    size_t tree_height() const override {
        return pgm_.height();
    }

    std::string name() const override {
        return "pgm_eps" + std::to_string(Epsilon);
    }

private:
    const int64_t* keys_;
    size_t n_;
    InspectablePGMIndex<int64_t, Epsilon, 4, float> pgm_;
};

inline std::unique_ptr<SearchStrategy> create_pgm_strategy(size_t epsilon, const int64_t* keys, size_t n) {
    switch (epsilon) {
        case 4:    return std::make_unique<PGMStrategy<4>>(keys, n);
        case 8:    return std::make_unique<PGMStrategy<8>>(keys, n);
        case 16:   return std::make_unique<PGMStrategy<16>>(keys, n);
        case 32:   return std::make_unique<PGMStrategy<32>>(keys, n);
        case 64:   return std::make_unique<PGMStrategy<64>>(keys, n);
        case 128:  return std::make_unique<PGMStrategy<128>>(keys, n);
        case 256:  return std::make_unique<PGMStrategy<256>>(keys, n);
        case 512:  return std::make_unique<PGMStrategy<512>>(keys, n);
        case 1024: return std::make_unique<PGMStrategy<1024>>(keys, n);
        case 2048: return std::make_unique<PGMStrategy<2048>>(keys, n);
        case 4096: return std::make_unique<PGMStrategy<4096>>(keys, n);
        default:
            throw std::invalid_argument("Unsupported PGM epsilon value: " + std::to_string(epsilon));
    }
}
