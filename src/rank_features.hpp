#pragma once

#include "metadata_selector.hpp"
#include "radix_binary.hpp"

namespace rank_cost {

// All three scales reuse the endpoints and midpoints of describe()'s 256
// intervals. Quantiles are in ranks, not key units. Skip flat intervals,
// whose interpolation is undefined, and keep the duplicate feature.
constexpr size_t feature_count = 12;
using Features = std::array<double, feature_count>;
constexpr std::array<size_t, 6> strides{123, 245, 489, 977, 1954, 3907};

// Calibrate the same byte budgets (64 to 2 KiB) for each snapshot size.
inline auto training_strides(size_t n) {
    auto result = strides;
    for (size_t i = 0; i < result.size(); ++i)
        result[i] = 1 + (n - 1) / (8192u >> i);
    return result;
}

using Collisions = std::array<double, 3>;

// Sample pairs of ranks at 1, 4 and 16 times the nominal bucket width
// (rounded up to a power of two). No table or query stream is needed.
inline Collisions collisions(const std::vector<int64_t>& keys, unsigned bits) {
    Collisions result{};
    if (keys.size() < 2 || !bits) return result;
    const auto first = radix::ordered(keys.front());
    const auto shift = radix::shift_bits(radix::ordered(keys.back()) - first, bits);
    auto prefix = [&](size_t i) { return (radix::ordered(keys[i]) - first) >> shift; };
    size_t distance = 1;
    while (distance <= ((keys.size() - 1) >> bits)) distance *= 2;
    for (auto& value : result) {
        if (distance >= keys.size()) break;
        const auto range = keys.size() - distance;
        const auto count = std::min<size_t>(range, 256);
        size_t hits = 0;
        for (size_t j = 0; j < count; ++j) {
            const auto i = (2*j + 1) * range / (2*count);
            hits += prefix(i) == prefix(i + distance);
        }
        value = static_cast<double>(hits) / count;
        distance *= 4;
    }
    return result;
}

inline Features describe(const std::vector<int64_t>& keys) {
    const auto s = metadata::describe(keys);
    Features out{s.duplicate, s.local_bend, s.span_skew};
    if (keys.size() < 3) return out;
    const size_t last = keys.size() - 1, count = std::min<size_t>(256, last);
    auto rank = [=](size_t i) { return last / count * i + last % count * i / count; };
    auto gap = [&](size_t i, size_t j) {
        return static_cast<double>(static_cast<uint64_t>(keys[j]) - static_cast<uint64_t>(keys[i]));
    };
    std::array<double, 256> errors{};
    size_t k = 3;
    for (size_t width : {1u, 2u, 4u}) {
        size_t n = 0, exceeded = 0;
        for (size_t i = 0; i + width <= count; ++i) {
            const auto a = rank(i), b = rank(i + width);
            const auto mid = width == 1 ? a + (b - a) / 2 : rank(i + width / 2);
            if (mid == a || keys[a] == keys[b]) continue;
            const auto error = std::abs((b - a) * gap(a, mid) / gap(a, b) - (mid - a));
            errors[n++] = error;
            exceeded += error > 2 * 64;
        }
        if (n) {
            std::sort(errors.begin(), errors.begin() + n);
            out[k] = (errors[(n-1)/2] + errors[n/2]) * 0.5;
            out[k+1] = errors[(n*9 - 1)/10];
            out[k+2] = static_cast<double>(exceeded) / n;
        }
        k += 3;
    }
    return out;
}

}  // namespace rank_cost
