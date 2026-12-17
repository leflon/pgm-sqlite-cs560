#pragma once

#include "rank_features.hpp"

namespace rank_cost {

using Weights = std::array<double, feature_count + 1>;
using RbsWeights = std::array<double, 1 + std::tuple_size<Collisions>::value>;
struct Cost {
    double setup = 0, seek = 0;
    double at(size_t h) const { return setup + h*seek; }
    Cost operator+(Cost other) const { return {setup + other.setup, seek + other.seek}; }
};

struct Model {
    size_t training_rows = 0;
    std::array<size_t, strides.size()> sparse_strides = strides;
    size_t count = 0;
    double size_log_offset = 0;
    std::array<Weights, 2 * (1 + strides.size()) + 1> weights{};
    bool has_rbs = false;
    bool use_margin = false;
    bool all_margins = false;
    std::array<Cost, 1 + strides.size()> base_mae{};
    std::array<std::array<RbsWeights, 2>, radix::max_bits - radix::min_bits + 1> rbs{};
    std::array<Cost, radix::max_bits - radix::min_bits + 1> rbs_mae{};
};

inline Model read_model(std::istream& input, std::string token) {
    Model m;
    if (!(input >> m.training_rows >> m.count >> m.size_log_offset) || !m.training_rows ||
        m.training_rows > UINT32_MAX ||
        (token != "rank-v1" && !((token == "rank-rbs-v1" || token == "rank-rbs-v2" || token == "rank-rbs-v3")
                                  && m.count == feature_count)) ||
        (m.count != 3 && m.count != feature_count) || !std::isfinite(m.size_log_offset) || m.size_log_offset > 0)
        throw std::invalid_argument("rank model has invalid header");
    m.has_rbs = token != "rank-v1";
    m.all_margins = token == "rank-rbs-v3";
    m.use_margin = m.all_margins || token == "rank-rbs-v2";
    // Legacy files start directly with pgm64_setup and use the original grid.
    if ((input >> std::ws).peek() == 's') {
        if (!(input >> token) || token != "strides" || m.training_rows < 8192)
            throw std::invalid_argument("invalid sparse calibration header");
        for (auto& stride : m.sparse_strides)
            if (!(input >> stride)) throw std::invalid_argument("missing sparse stride");
        if (m.sparse_strides != training_strides(m.training_rows))
            throw std::invalid_argument("sparse strides do not match training size");
    }
    auto base_name = [&](size_t i) {
        return i == 0 ? "pgm64" : "sparse" + std::to_string(m.sparse_strides[i-1]);
    };
    auto read_mae = [&](const std::string& name, Cost& c) {
        if (!(input >> token >> c.setup >> c.seek) || token != name + "_mae" ||
            !std::isfinite(c.setup) || !std::isfinite(c.seek) || c.setup < 0 || c.seek < 0)
            throw std::invalid_argument("invalid error estimates for " + name);
    };
    for (size_t i = 0; i < m.weights.size(); ++i) {
        std::string expected = "log_bytes";
        if (i + 1 < m.weights.size()) {
            expected = base_name(i/2);
            expected += i % 2 ? "_seek" : "_setup";
        }
        if (!(input >> token) || token != expected) throw std::invalid_argument("missing rank target: " + expected);
        for (size_t j = 0; j <= m.count; ++j) {
            auto& value = m.weights[i][j];
            if (!(input >> value) || !std::isfinite(value)) throw std::invalid_argument("invalid rank coefficient");
        }
    }
    if (m.all_margins) {
        for (size_t i = 0; i < m.base_mae.size(); ++i)
            read_mae(base_name(i), m.base_mae[i]);
    }
    if (m.has_rbs) {
        for (unsigned bits = radix::min_bits; bits <= radix::max_bits; ++bits) {
            auto& pair = m.rbs[bits - radix::min_bits];
            for (size_t i = 0; i < pair.size(); ++i) {
                const auto expected = "rbs" + std::to_string(bits) + (i ? "_seek" : "_setup");
                if (!(input >> token) || token != expected)
                    throw std::invalid_argument("missing rank target: " + expected);
                for (auto& w : pair[i])
                    if (!(input >> w) || !std::isfinite(w)) throw std::invalid_argument("invalid RBS coefficient");
            }
            if (m.use_margin) read_mae("rbs" + std::to_string(bits), m.rbs_mae[bits - radix::min_bits]);
        }
    }
    return m;
}

inline Model load(const std::string& path, size_t rows) {
    std::ifstream input(path);
    std::string token;
    if (!(input >> token) || rows == 0) throw std::invalid_argument("empty rank model or snapshot");
    Model best;
    if (token != "rank-sizes-v1") {
        best = read_model(input, token);
        if (best.training_rows != rows)
            throw std::invalid_argument("different snapshot size: use a rank-sizes-v1 model");
    } else {
        // Only bundles opt in to transfer. Pick the closest multiplicative
        // size, preferring the larger calibration on exact geometric ties.
        size_t count, previous = 0;
        if (!(input >> count) || !count) throw std::invalid_argument("empty size bundle");
        double distance = std::numeric_limits<double>::infinity();
        for (size_t i = 0; i < count; ++i) {
            if (!(input >> token) || token != "rank-rbs-v3")
                throw std::invalid_argument("size bundle requires complete v3 models");
            const auto candidate = read_model(input, token);
            const size_t n = candidate.training_rows;
            if (n <= previous || n < 8192 || candidate.sparse_strides != training_strides(n))
                throw std::invalid_argument("invalid size or order in rank bundle");
            previous = n;
            const double ratio = double(std::max(n, rows)) / std::min(n, rows);
            if (ratio <= distance) {
                best = candidate;
                distance = ratio;
            }
        }
    }
    if (input >> token) throw std::invalid_argument("unexpected rank model data");
    return best;
}

struct Pick {
    size_t candidate, stride;
    double pgm_delta, sparse_delta, pgm_size_estimate;
    unsigned bits = 0;
    double rbs_delta = 0;
    double pgm_margin = 0, sparse_margin = 0, rbs_margin = 0;
    Collisions collision{};
    // Lowest predicted cost among the candidates with known buffer sizes.
    size_t on_pgm_reject = 0;
};

// The online policy only sees this table. Its construction needs no horizon.
struct Forecast {
    Cost pgm, sparse, rbs;
    Cost pgm_margin, sparse_margin, rbs_margin;
    size_t stride = 0;
    unsigned bits = 0;
    double pgm_size = 0;
    Collisions collision{};
};

inline Forecast forecast(const std::vector<int64_t>& keys, size_t cap, const Model& m) {
    // No lookups or indexes are built during selection. All costs are
    // relative to an unindexed binary search on the same snapshot.
    Features x{};
    if (m.count == 3) {
        const auto s = metadata::describe(keys);
        x = {s.duplicate, s.local_bend, s.span_skew};
    } else {
        x = describe(keys);
        for (size_t i = 3; i < x.size(); ++i) if (i % 3 != 2) x[i] = std::log1p(x[i]);
    }
    auto predict = [&](size_t j) {
        const auto& row = m.weights[j];
        double v = row[0];
        for (size_t i = 0; i < m.count; ++i) v += row[i+1]*x[i];
        return v;
    };
    auto cost = [&](size_t i) { return Cost{predict(2*i), predict(2*i+1)}; };
    const size_t slots = cap / sizeof(int64_t);
    const size_t stride = slots ? (keys.size() - 1)/slots + 1 : 0;
    const auto& grid = m.sparse_strides;
    // Compare the same budget in the training snapshot, while the live
    // index always uses the stride computed from the actual row count.
    const size_t calibrated = slots ? (m.training_rows - 1)/slots + 1 : 0;
    // No search across strides. The budget determines the stride, as in the
    // fixed control. Interpolate in log stride between calibrated anchor points.
    auto it = std::lower_bound(grid.begin(), grid.end(), calibrated);
    const size_t j = std::min<size_t>(grid.size()-1, it-grid.begin());
    Forecast f;
    f.stride = stride;
    f.sparse = cost(1+j);
    if (m.use_margin) {
        f.pgm_margin = m.base_mae[0];
        f.sparse_margin = m.base_mae[1+j];
    }
    if (j && calibrated < grid[j]) {
        const double t = std::log(double(calibrated)/grid[j-1]) / std::log(double(grid[j])/grid[j-1]);
        auto interpolate = [t](Cost lo, Cost hi) {
            return Cost{(1-t)*lo.setup + t*hi.setup, (1-t)*lo.seek + t*hi.seek};
        };
        f.sparse = interpolate(cost(j), f.sparse);
        if (m.use_margin) f.sparse_margin = interpolate(m.base_mae[j], f.sparse_margin);
    }
    f.pgm = cost(0);
    f.pgm_size = std::exp(predict(m.weights.size()-1) + m.size_log_offset);
    if (m.has_rbs) f.bits = radix::budget_bits(cap);
    if (f.bits) {
        f.collision = collisions(keys, f.bits);
        const auto& pair = m.rbs[f.bits - radix::min_bits];
        auto rbs_predict = [&](const RbsWeights& w) {
            double y = w[0];
            for (size_t i = 0; i < f.collision.size(); ++i) y += w[i+1] * f.collision[i];
            return y;
        };
        f.rbs = {rbs_predict(pair[0]), rbs_predict(pair[1])};
        if (m.use_margin) f.rbs_margin = m.rbs_mae[f.bits - radix::min_bits];
    }
    // PGM and RBS build by scanning the array. Sparse visits one key per
    // block, so at fixed memory its build does not get the same multiplier.
    if (m.training_rows != keys.size()) {
        const double ratio = double(keys.size()) / m.training_rows;
        for (auto* c : {&f.pgm, &f.rbs, &f.pgm_margin, &f.rbs_margin}) c->setup *= ratio;
        f.pgm_size *= ratio;
    }
    for (auto c : {f.pgm, f.sparse, f.rbs, f.pgm_margin, f.sparse_margin, f.rbs_margin})
        if (!std::isfinite(c.setup) || !std::isfinite(c.seek) || !std::isfinite(f.pgm_size))
            throw std::runtime_error("non-finite rank prediction");
    return f;
}

inline Pick choose(const std::vector<int64_t>& keys, size_t h, size_t cap, const Model& m) {
    const auto f = forecast(keys, cap, m);
    const double pgm = f.pgm.at(h) + f.pgm_margin.at(h);
    const double sparse = f.sparse.at(h) + f.sparse_margin.at(h);
    const size_t base = f.stride && sparse < 0 ? 2 : 0;
    const double base_cost = base ? sparse : 0;
    const bool prefer_pgm = f.stride && f.pgm_size <= cap && pgm < base_cost;
    Pick pick{prefer_pgm ? 1 : base, f.stride, f.pgm.at(h), f.sparse.at(h), f.pgm_size};
    pick.on_pgm_reject = base;
    pick.bits = f.bits;
    pick.collision = f.collision;
    pick.rbs_delta = f.rbs.at(h);
    pick.pgm_margin = f.pgm_margin.at(h);
    pick.sparse_margin = f.sparse_margin.at(h);
    pick.rbs_margin = f.rbs_margin.at(h);
    const double score = pick.rbs_delta + pick.rbs_margin;
    if (!std::isfinite(pgm) || !std::isfinite(sparse) || !std::isfinite(score))
        throw std::runtime_error("non-finite rank prediction");
    if (pick.bits) {
        if (score < base_cost) pick.on_pgm_reject = 3;
        if (score < (prefer_pgm ? pgm : base_cost)) pick.candidate = 3;
    }
    return pick;
}

}  // namespace rank_cost
