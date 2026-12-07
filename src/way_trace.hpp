#pragma once

#include "dataset.hpp"

#include <algorithm>
#include <filesystem>
#include <fstream>
#include <random>
#include <sstream>
#include <stdexcept>
#include <unordered_set>

struct WayReference {
    int64_t key;
    double latitude, longitude;
};

struct WaySample {
    std::vector<WayReference> references;
    std::vector<int64_t> way_ids;
};

struct WaySplit {
    WaySample calibration, evaluation;
};

inline WaySplit load_way_split(const std::filesystem::path& file, const Dataset& ds,
                               size_t calibration_count, size_t evaluation_count,
                               uint64_t seed, bool shuffled) {
    struct Way {
        int64_t id;
        std::vector<int64_t> nodes;
    };
    std::ifstream input(file);
    std::string line;
    if (!input || !std::getline(input, line))
        throw std::runtime_error("cannot read highway trace: " + file.string());
    if (!line.empty() && line.back() == '\r') line.pop_back();
    if (line != "way_id\tnode_ids")
        throw std::runtime_error("expected the highway TSV from prepare_osm.py");

    std::vector<Way> ways;
    std::unordered_set<int64_t> seen;
    while (std::getline(input, line)) {
        std::istringstream fields(line);
        Way way{};
        if (!(fields >> way.id) || !seen.insert(way.id).second)
            throw std::runtime_error("invalid or duplicate highway way ID");
        int64_t node;
        while (fields >> std::ws && !fields.eof()) {
            if (!(fields >> node)) throw std::runtime_error("invalid node ID in highway trace");
            way.nodes.push_back(node);
        }
        if (way.nodes.size() < 2) throw std::runtime_error("highway way needs at least two nodes");
        ways.push_back(std::move(way));
    }
    if (input.bad() || ways.empty()) throw std::runtime_error("unreadable or empty highway trace");

    std::mt19937_64 rng(seed);
    size_t index = rng() % ways.size();
    size_t remaining = ways.size();
    // Walk the file cyclically at most once. Discard the unused suffix of
    // the final calibration way so evaluation always starts on a new way.
    auto take = [&](size_t count) {
        WaySample sample;
        while (sample.references.size() < count) {
            if (!remaining) throw std::runtime_error("too few disjoint ways for requested lookup counts");
            const Way& way = ways[index];
            sample.way_ids.push_back(way.id);
            for (int64_t node : way.nodes) {
                const auto it = std::lower_bound(ds.keys.begin(), ds.keys.end(), node);
                if (it == ds.keys.end() || *it != node)
                    throw std::runtime_error("highway node absent from snapshot: " + std::to_string(node));
                const size_t pos = static_cast<size_t>(it - ds.keys.begin());
                sample.references.push_back({node, ds.lats[pos], ds.lons[pos]});
                if (sample.references.size() == count) break;
            }
            index = (index + 1) % ways.size();
            --remaining;
        }
        return sample;
    };
    WaySplit split;
    split.calibration = take(calibration_count);
    split.evaluation = take(evaluation_count);
    if (shuffled) {
        std::shuffle(split.calibration.references.begin(), split.calibration.references.end(), rng);
        std::shuffle(split.evaluation.references.begin(), split.evaluation.references.end(), rng);
    }
    return split;
}
