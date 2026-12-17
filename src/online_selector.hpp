#pragma once

#include "rank_selector.hpp"
#include <limits>

namespace rank_cost {

// The only input supplied after construction is the number of probes already
// served by the current strategy. No stream length, probes or timings.
class OnlineSelector {
public:
    enum Arm : size_t { binary, pgm, sparse, rbs };
    static constexpr size_t never = std::numeric_limits<size_t>::max();

    OnlineSelector(const Forecast& f, size_t cap)
        : costs_{{{}, f.pgm + f.pgm_margin, f.sparse + f.sparse_margin, f.rbs + f.rbs_margin}},
          allowed_{{true, f.stride != 0 && f.pgm_size <= cap, f.stride != 0, f.bits != 0}} {
        for (auto& c : costs_) {
            if (!std::isfinite(c.setup) || !std::isfinite(c.seek))
                throw std::runtime_error("non-finite online cost");
            // Setup is the fitted incremental cost over Binary. A negative
            // estimate cannot earn credit toward another switch.
            c.setup = std::max(0., c.setup);
        }
        schedule();
    }

    size_t current() const { return active_; }
    size_t threshold() const { return threshold_; }
    Cost cost(size_t id) const { return costs_.at(id); }

    // Multiple candidates may cross within a batch. Take the largest
    // predicted surplus, keeping the current index if none has paid off.
    size_t next(size_t served) const {
        if (!served || served < threshold_) return active_;
        size_t best = active_;
        double surplus = 0;
        for (size_t j = 0; j < costs_.size(); ++j) {
            const double gain = costs_[active_].seek - costs_[j].seek;
            if (!allowed_[j] || gain <= 0) continue;
            if (static_cast<double>(served) < costs_[j].setup / gain) continue;
            const double saved = std::max(0., served * gain - costs_[j].setup);
            if (saved > surplus || (saved == 0 && best == active_)) {
                best = j;
                surplus = saved;
            }
        }
        return best;
    }

    // Reconsider the remaining candidates on the same credit. If none
    // qualifies, restore the previous index. Never retry a rejected build.
    void reject(size_t id) {
        if (id == active_) throw std::logic_error("cannot reject the current strategy");
        allowed_.at(id) = false;
        schedule();
    }

    void activate(size_t id) {
        if (!allowed_.at(id)) throw std::logic_error("ineligible online strategy");
        active_ = id;
        schedule();
    }

private:
    void schedule() {
        threshold_ = never;
        for (size_t j = 0; j < costs_.size(); ++j) {
            const double gain = costs_[active_].seek - costs_[j].seek;
            if (!allowed_[j] || gain <= 0) continue;
            const double n = std::ceil(costs_[j].setup / gain);
            if (n < static_cast<double>(never))
                threshold_ = std::min(threshold_, std::max<size_t>(1, static_cast<size_t>(n)));
        }
    }

    std::array<Cost, 4> costs_;
    std::array<bool, 4> allowed_;
    size_t active_ = binary;
    size_t threshold_ = never;
};

} // namespace rank_cost
