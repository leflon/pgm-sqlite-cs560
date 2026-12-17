#pragma once

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <fstream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

namespace metadata {

// All three values are dimensionless. Only the sampled ranks are accessed.
struct Stats {
    double duplicate = 0, local_bend = 0, span_skew = 0;
};

inline Stats describe(const std::vector<int64_t>& keys) {
    Stats stats;
    if (keys.size() < 2) return stats;
    const size_t last = keys.size() - 1;
    const size_t count = std::min<size_t>(last, 256);
    auto rank = [&](size_t i) { return (last / count) * i + (last % count) * i / count; };
    auto width = [&](size_t a, size_t b) {
        return static_cast<double>(static_cast<uint64_t>(keys[b]) - static_cast<uint64_t>(keys[a]));
    };
    const double domain = width(0, last);
    for (size_t i = 0; i < count; ++i) {
        const size_t begin = rank(i), end = rank(i + 1), mid = begin + (end - begin) / 2;
        stats.duplicate += keys[mid] == keys[mid + 1];
        const size_t radius = std::min({size_t{32}, mid, last - mid});
        const double local = width(mid - radius, mid + radius);
        if (local > 0) stats.local_bend += std::abs(2 * width(mid - radius, mid) / local - 1);
        if (domain > 0) stats.span_skew += std::abs(width(begin, end) / domain
                                              - static_cast<double>(end - begin) / last);
    }
    stats.duplicate /= count;
    stats.local_bend /= count;
    stats.span_skew *= 0.5;
    return stats;
}

struct Cost { double setup, per_query; };
using Costs = std::array<Cost, 3>;
struct Profile { std::string name; Stats stats; std::vector<Costs> repeats; };

inline std::vector<Profile> load(const std::string& path) {
    std::ifstream file(path);
    if (!file) throw std::runtime_error("cannot open metadata model: " + path);
    std::vector<Profile> profiles;
    std::string line, extra;
    size_t repeat_count = 1;
    bool paired = false;
    while (std::getline(file, line)) {
        std::istringstream row(line);
        Profile p{};
        row >> p.name;
        if (profiles.empty() && !paired && p.name == "paired-v2") {
            long long count;
            if (!(row >> count) || count <= 0 || count % 6 || (row >> extra))
                throw std::runtime_error("invalid paired metadata header");
            paired = true;
            repeat_count = static_cast<size_t>(count);
            continue;
        }
        if (p.name == "paired-v2" ||
            !(row >> p.stats.duplicate >> p.stats.local_bend >> p.stats.span_skew))
            throw std::runtime_error("invalid metadata profile");
        for (double x : {p.stats.duplicate, p.stats.local_bend, p.stats.span_skew})
            if (!std::isfinite(x) || x < 0 || x > 1.0000001) throw std::runtime_error("invalid key statistics");
        for (size_t r = 0; r < repeat_count; ++r) {
            Costs costs{};
            // Paired rows omit binary: its difference from itself is exactly zero.
            for (size_t i = paired ? 1 : 0; i < costs.size(); ++i) {
                auto& c = costs[i];
                if (!(row >> c.setup >> c.per_query) || !std::isfinite(c.setup) || !std::isfinite(c.per_query)
                        || (!paired && (c.setup < 0 || c.per_query < 0)))
                    throw std::runtime_error("invalid metadata cost");
            }
            p.repeats.push_back(costs);
        }
        if (row >> extra) throw std::runtime_error("unexpected metadata profile column");
        if (std::any_of(profiles.begin(), profiles.end(), [&](const auto& x) { return x.name == p.name; }))
            throw std::runtime_error("duplicate metadata profile");
        profiles.push_back(std::move(p));
    }
    if (profiles.empty()) throw std::runtime_error("empty metadata model");
    return profiles;
}

struct Pick { Stats stats; size_t profile, candidate; };

inline Pick choose(const std::vector<int64_t>& keys, size_t queries, const std::vector<Profile>& profiles) {
    const Stats s = describe(keys);
    const auto distance = [&](const Profile& p) {
        const double a = p.stats.duplicate - s.duplicate, b = p.stats.local_bend - s.local_bend,
                     c = p.stats.span_skew - s.span_skew;
        return a*a + b*b + c*c;
    };
    const auto p = std::min_element(profiles.begin(), profiles.end(),
                                    [&](const auto& a, const auto& b) { return distance(a) < distance(b); });
    std::array<double, 3> scores{};
    const auto cost = [&](const Cost& c) { return c.setup + queries * c.per_query; };
    if (p->repeats.size() == 1) {
        // Headerless models store absolute, independently fitted coefficients.
        std::transform(p->repeats[0].begin(), p->repeats[0].end(), scores.begin(), cost);
    } else {
        std::vector<double> differences(p->repeats.size());
        for (size_t k = 1; k < scores.size(); ++k) {
            std::transform(p->repeats.begin(), p->repeats.end(), differences.begin(),
                           [&](const Costs& row) { return cost(row[k]); });
            std::sort(differences.begin(), differences.end());
            const size_t mid = differences.size() / 2;
            scores[k] = differences[mid - 1] * 0.5 + differences[mid] * 0.5;
        }
    }
    const auto winner = std::min_element(scores.begin(), scores.end());
    return {s, static_cast<size_t>(p - profiles.begin()), static_cast<size_t>(winner - scores.begin())};
}

} // namespace metadata
