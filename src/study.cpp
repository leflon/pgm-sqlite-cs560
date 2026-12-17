#include "study.hpp"

#include <fstream>
#include <iomanip>
#include <iostream>
#include <limits>
#include <tuple>

namespace study {
size_t number(const std::string& value) {
    if (value.empty() || value.find_first_not_of("0123456789") != std::string::npos)
        throw std::invalid_argument("expected a nonnegative integer: " + value);
    return std::stoull(value);
}

Options options(int argc, char** argv, fs::path default_output) {
    if (argc < 2 || (std::string(argv[1]) != "cost" && std::string(argv[1]) != "planner" &&
                     std::string(argv[1]) != "trace"))
        throw std::invalid_argument("study mode: cost|planner|trace [--source skew|dense|SOSD_PATH|osm:PATH] "
            "[--n N] [--session POINTS,RANGES] [--calibration-session POINTS,RANGES] "
            "[--sparse-stride N] [--shared-candidates|--reference-candidates] [--repeats N] [--seed N] [--output-dir PATH]; "
            "trace: --source osm:PATH --ways TSV [--calibration-queries K] [--queries Q] "
            "[--budget-bytes B] [--order way|shuffled]");
    Options o;
    o.output = std::move(default_output);
    o.mode = argv[1];
    if (o.mode == "trace") o.n = 0;
    for (int i = 2; i < argc; ++i) {
        std::string key = argv[i];
        if (key == "--shared-candidates" || key == "--reference-candidates") {
            if (o.mode != "cost") throw std::invalid_argument(key + " requires cost mode");
            const auto set = key == "--shared-candidates" ? CandidateSet::Shared : CandidateSet::Reference;
            if (o.candidate_set != CandidateSet::Default && o.candidate_set != set)
                throw std::invalid_argument("choose one cost candidate set");
            o.candidate_set = set;
            continue;
        }
        if (i + 1 == argc) throw std::invalid_argument("missing value for " + key);
        std::string value = argv[++i];
        if (key == "--source") o.source = value;
        else if (key == "--output-dir") o.output = value;
        else if (key == "--n") o.n = number(value);
        else if ((key == "--session" || key == "--calibration-session") && o.mode == "cost") {
            auto comma = value.find(',');
            if (comma == std::string::npos) throw std::invalid_argument("expected " + key + " POINTS,RANGES");
            auto counts = std::make_pair(number(value.substr(0, comma)), number(value.substr(comma + 1)));
            if (key == "--session") o.sessions.push_back(counts);
            else {
                if (!counts.first || !counts.second)
                    throw std::invalid_argument("calibration needs both point and range queries");
                o.calibration_session = counts;
            }
        }
        else if (key == "--repeats") o.repeats = number(value);
        else if (key == "--seed") o.seed = number(value);
        else if (key == "--sparse-stride" && o.mode == "cost") o.sparse_stride = number(value);
        else if (key == "--ways" && o.mode == "trace") o.ways = value;
        else if (key == "--calibration-queries" && o.mode == "trace") o.calibration_queries = number(value);
        else if (key == "--queries" && o.mode == "trace") o.queries = number(value);
        else if (key == "--budget-bytes" && o.mode == "trace") o.budget_bytes = number(value);
        else if (key == "--order" && o.mode == "trace") o.trace_order = value;
        else throw std::invalid_argument("unknown option: " + key);
    }
    if (!o.repeats) throw std::invalid_argument("--repeats must be positive");
    if (o.candidate_set == CandidateSet::Shared && !o.sparse_stride)
        throw std::invalid_argument("--shared-candidates requires a positive sparse stride");
    if (o.mode == "trace" && (o.source.compare(0, 4, "osm:") != 0 || o.ways.empty() ||
                              !o.queries || !o.calibration_queries ||
                              (o.trace_order != "way" && o.trace_order != "shuffled")))
        throw std::invalid_argument("trace needs an OSM source, --ways, positive lookup counts and --order way|shuffled");
    if (o.sessions.empty()) o.sessions.emplace_back(20'000, 200);
    return o;
}

std::shared_ptr<Dataset> dataset(const Options& o) {
    if (o.source == "dense") return Dataset::make_uniform_dense(o.n);
    if (o.source.compare(0, 4, "osm:") == 0) return Dataset::load_osm_binary(o.source.substr(4), o.n);
    if (o.source != "skew") return Dataset::load_sosd_binary(o.source, o.n, true);
    auto ds = Dataset::make_uniform_dense(o.n);
    ds->name = "skew_" + std::to_string(o.n);
    // Alternating dense and sparse stretches with duplicate keys, independent of the query seed.
    std::mt19937_64 rng(42);
    int64_t key = 42;
    for (size_t i = 0; i < ds->size(); ++i) {
        if (i % 11 != 0) key += 1 + rng() % (i / 193 % 2 ? 4096 : 4);
        ds->keys[i] = key;
    }
    return ds;
}

std::string csv_field(const std::string& value) {
    std::string out = "\"";
    for (char c : value) {
        if (c == '"') out += '"';
        out += c;
    }
    return out + '"';
}

void run_cost(const Options& o, const Dataset& ds, std::ostream& out, const MeasureCost& measure,
              const std::vector<Candidate>& references) {
    out << "dataset,n,phase,repeat,seed,setup_name,index_bytes,build_time_ns,setup_ns,point_queries,"
           "range_queries,point_total_ns,range_total_ns,total_ns,checksum";
#ifdef PGM_PROFILE_SEEKS
    out << ",seek_calls,seek_ns";
#endif
    out << '\n';
    std::mt19937_64 order(o.seed);
    std::vector<Candidate> candidates;
    if (o.candidate_set == CandidateSet::Shared) {
        candidates = {{"binary", 0}, {"pgm", 64}, {"sparse", o.sparse_stride}};
    } else if (o.candidate_set == CandidateSet::Reference) {
        candidates = {{"binary", 0}, {"pgm", 64}, {"btree", 0}, {"native_index", 0}};
    } else {
        candidates = {{"binary", 0}, {"pgm", 16}, {"pgm", 64}, {"pgm", 256}, {"pgm", 1024}};
        if (o.sparse_stride) candidates.push_back({"sparse", o.sparse_stride});
        candidates.insert(candidates.end(), references.begin(), references.end());
    }
    auto sessions = o.sessions;
    sessions.insert(sessions.begin(), o.calibration_session);
    for (size_t batch = 0; batch < sessions.size(); ++batch) {
        bool calibration = batch == 0;
        auto [point_count, range_count] = sessions[batch];
        for (size_t rep = 0; rep < o.repeats; ++rep) {
            const uint64_t seed = o.seed + 4 * rep + (calibration ? 0 : 2);
            auto points = make_point_workload(ds, point_count, seed);
            auto ranges = make_range_workload(ds, range_count, seed + 1);
            std::vector<Query> mixed;
            if (!calibration) {
                mixed = points;
                mixed.insert(mixed.end(), ranges.begin(), ranges.end());
                std::mt19937_64 shuffle(seed);
                std::shuffle(mixed.begin(), mixed.end(), shuffle);
            }
            std::shuffle(candidates.begin(), candidates.end(), order);
            std::optional<uint64_t> expected_checksum;
            for (const auto& candidate : candidates) {
                const auto timing = measure(candidate, {points, ranges, mixed, calibration});
                if (expected_checksum && timing.checksum != *expected_checksum)
                    throw std::runtime_error("session result checksum mismatch: " + timing.name);
                expected_checksum = timing.checksum;
                out << csv_field(ds.name) << ',' << ds.size() << ',' << (calibration ? "calibration" : "heldout")
                    << ',' << rep << ',' << seed << ',' << timing.name << ',';
                if (timing.bytes) out << *timing.bytes;
                out << ',' << timing.build_ns << ',' << timing.setup_ns << ',' << points.size() << ',' << ranges.size() << ','
                    << (calibration ? std::to_string(timing.point_ns) : "") << ','
                    << (calibration ? std::to_string(timing.range_ns) : "") << ',' << timing.total_ns << ',' << timing.checksum;
#ifdef PGM_PROFILE_SEEKS
                if (timing.bytes) {
                    if (timing.seek_calls != points.size() + ranges.size())
                        throw std::runtime_error("expected one lower-bound seek per query: " + timing.name);
                    out << ',' << timing.seek_calls << ',' << timing.seek_ns;
                } else {
                    out << ",,";
                }
#endif
                out << '\n';
            }
        }
    }
}

struct TraceProfile {
    Candidate candidate;
    TraceTiming training;
    double prediction = 0;
};

void run_trace(const Options& o, const Dataset& ds, std::ostream& out, const MeasureTrace& time_trace) {
    const auto split = load_way_split(o.ways, ds, o.calibration_queries, o.queries, o.seed,
                                      o.trace_order == "shuffled");
    std::vector<Candidate> candidates{{"binary", 0}};
    const size_t entries = o.budget_bytes / sizeof(int64_t);
    if (entries) {
        const size_t stride = ds.size() / entries + (ds.size() % entries != 0);
        candidates.push_back({"sparse", stride});
        candidates.push_back({"pgm", 64});
    }
    out << "dataset,n,seed,order,budget_bytes,repeat,calibration_queries,heldout_queries,"
           "calibration_ways,heldout_ways,calibration_first_way,calibration_last_way,heldout_first_way,heldout_last_way,"
           "setup_name,index_bytes,eligible,selected,calibration_wall_ns,train_setup_ns,train_read_ns,predicted_ns,"
           "heldout_setup_ns,heldout_read_ns,heldout_total_ns,policy_total_ns\n";
    out << std::setprecision(17);
    std::mt19937_64 order(o.seed);
    for (size_t rep = 0; rep < o.repeats; ++rep) {
        std::vector<TraceProfile> profiles;
        const auto start = Clock::now();
        std::shuffle(candidates.begin(), candidates.end(), order);
        for (const auto& candidate : candidates) {
            TraceProfile profile{candidate, {"binary"}};
            if (candidates.size() > 1) {
                profile.training = time_trace(candidate, split.calibration, o.budget_bytes);
                profile.prediction = profile.training.bytes <= o.budget_bytes
                    ? profile.training.setup_ns + static_cast<double>(profile.training.read_ns) *
                                                  o.queries / o.calibration_queries
                    : std::numeric_limits<double>::infinity();
            }
            profiles.push_back(std::move(profile));
        }
        const auto best = std::min_element(profiles.begin(), profiles.end(), [](const auto& a, const auto& b) {
            return std::tie(a.prediction, a.training.bytes, a.training.name) <
                   std::tie(b.prediction, b.training.bytes, b.training.name);
        });
        const std::string chosen = best->training.name;
        const uint64_t fit_ns = candidates.size() > 1 ? ns_since(start) : 0;

        // Freeze the choice before opening any held-out connection. A selected
        // binary session and the fixed-binary control share the same observation.
        std::shuffle(profiles.begin(), profiles.end(), order);
        uint64_t policy_ns = 0, binary_ns = 0;
        for (const auto& profile : profiles) {
            const auto& train = profile.training;
            const bool eligible = train.bytes <= o.budget_bytes;
            const bool selected = train.name == chosen;
            out << csv_field(ds.name) << ',' << ds.size() << ',' << o.seed << ',' << o.trace_order << ','
                << o.budget_bytes << ',' << rep << ',' << o.calibration_queries << ',' << o.queries << ','
                << split.calibration.way_ids.size() << ',' << split.evaluation.way_ids.size() << ','
                << split.calibration.way_ids.front() << ',' << split.calibration.way_ids.back() << ','
                << split.evaluation.way_ids.front() << ',' << split.evaluation.way_ids.back() << ','
                << train.name << ',' << train.bytes << ',' << eligible << ',' << selected << ',' << fit_ns << ','
                << train.setup_ns << ',' << train.read_ns << ',';
            if (eligible && candidates.size() > 1) out << profile.prediction;
            out << ',';
            if (eligible) {
                const auto heldout = time_trace(profile.candidate, split.evaluation, o.budget_bytes);
                if (heldout.bytes != train.bytes) throw std::runtime_error("index footprint changed on same snapshot");
                out << heldout.setup_ns << ',' << heldout.read_ns << ',' << heldout.total() << ',';
                if (selected) {
                    policy_ns = fit_ns + heldout.total();
                    out << policy_ns;
                }
                if (profile.candidate.strategy == "binary") binary_ns = heldout.total();
            } else {
                out << ",,,";
            }
            out << '\n';
        }
        std::cout << "repeat=" << rep << " selected=" << chosen << " calibration_ms=" << fit_ns / 1e6
                  << " policy_ms=" << policy_ns / 1e6 << " fixed_binary_ms=" << binary_ns / 1e6 << '\n';
    }
}

void write_results(const fs::path& file, const std::function<void(std::ostream&)>& write) {
    fs::create_directories(file.parent_path());
    std::random_device rng;
    const uint64_t nonce = (uint64_t(rng()) << 32) | rng();
    fs::path temporary = file;
    temporary += "." + std::to_string(nonce) + ".tmp";
    try {
        std::ofstream out;
        out.exceptions(std::ios::failbit | std::ios::badbit);
        out.open(temporary);
        write(out);
        out.close();
        fs::rename(temporary, file);
    } catch (...) {
        std::error_code ignored;
        fs::remove(temporary, ignored);
        throw;
    }
}
} // namespace study
