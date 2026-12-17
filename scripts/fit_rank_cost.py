"""Fit regularized setup and per-seek differences from synthetic calibration only."""
import argparse
import csv
import json
import math
from pathlib import Path
from statistics import mean, median, pstdev

from run_metadata_study import file_hash, require
from summarize_strategy_reuse import read_csv

FEATURES = ("duplicate", "local_bend", "span_skew", "p50_1", "p90_1", "over_1",
            "p50_2", "p90_2", "over_2", "p50_4", "p90_4", "over_4")


def strides_for(n):
    return tuple(1 + (n-1)//(8192 >> i) for i in range(6))


def arms_for(n):
    return ("binary", "pgm64", *(f"sparse{s}" for s in strides_for(n)))


def targets_for(n):
    return [f"{a}_{key}" for a in arms_for(n)[1:] for key in ("setup", "seek")] + ["log_bytes"]


def calibration_rows(files):
    # The original rank_training files predate the rows column and were all 1M.
    sizes = {int(r.get("rows", 1_000_000)) for f in files for r in read_csv(f)}
    require(len(sizes) == 1 and 8192 <= min(sizes) <= 2**32-1, "invalid or mixed calibration sizes")
    return sizes.pop()


STRIDES = strides_for(1_000_000)
ARMS = arms_for(1_000_000)
TARGETS = targets_for(1_000_000)


def transform(features, count):
    return [math.log1p(x) if i >= 3 and i % 3 != 2 else x for i, x in enumerate(features[:count])]


def paired_rounds(rounds, fast_quartile):
    """Rank complete rounds by total read time. Keep all arms paired."""
    if fast_quartile:
        rounds = sorted(rounds, key=lambda pair: pair[0])[:len(rounds)//4]
    require(bool(rounds), "too few calibration rounds")
    return [costs for _, costs in rounds]


def training_samples(files, fast_quartile=True):
    """Pair before aggregating. Never combine measurements with different probe streams."""
    arms = arms_for(calibration_rows(files))
    specs, observations = {}, {i: [] for i in range(48)}
    seen = set()
    for source in files:
        digest = file_hash(source)
        require(digest not in seen, "duplicate calibration file")
        seen.add(digest)
        rows = read_csv(source)
        by_key = {(int(r["profile"]), int(r["repeat"]), r["arm"]): r for r in rows}
        require(len(by_key) == len(rows) == len(observations)*len(arms)**2, "incomplete calibration")
        for profile, samples in observations.items():
            slots = {arm: set() for arm in arms}
            for rep in range(len(arms)):
                group = [by_key[profile, rep, a] for a in arms]
                ref = group[0]
                n = int(ref["queries"])
                require(n > 0 and int(ref["seed"]) == 713300 + rep and int(ref["index_bytes"]) == 0,
                        "invalid calibration seed or size")
                costs = []
                for r in group:
                    require(all(r[k] == ref[k] for k in ("checksum", "seed", "queries", *FEATURES)),
                            "unpaired calibration")
                    slots[r["arm"]].add(int(r["slot"]))
                    if r is not ref:
                        costs.extend((int(r["setup_ns"]) - int(ref["setup_ns"]),
                                      (int(r["read_ns"]) - int(ref["read_ns"]))/n))
                spec = tuple(float(ref[k]) for k in FEATURES), int(group[1]["index_bytes"])
                require(spec == specs.setdefault(profile, spec) and spec[1] > 0, "profile changed")
                samples.append((sum(int(r["read_ns"]) for r in group), costs))
            require(all(s == set(range(len(arms))) for s in slots.values()), "unbalanced timing slots")
    result = []
    for i, samples in observations.items():
        labels = [median(v) for v in zip(*paired_rounds(samples, fast_quartile))]
        result.append((specs[i][0], labels + [math.log(specs[i][1])]))
    return result


def ridge(samples, count, penalty):
    # Small positive definite system (at most 12 features) with 15 RHS columns.
    # Centre and scale in each training fold. Export weights in original feature units.
    x = [transform(f, count) for f, _ in samples]
    y = [v for _, v in samples]
    centres = [mean(col) for col in zip(*x)]
    scales = [pstdev(col) or 1.0 for col in zip(*x)]
    targets = [mean(col) for col in zip(*y)]
    z = [[(a-b)/c for a, b, c in zip(row, centres, scales)] for row in x]
    columns = list(zip(*z)) + list(zip(*y))
    matrix = [[sum(a*b for a, b in zip(col, other)) for other in columns] for col in columns[:count]]
    for i in range(count):
        matrix[i][i] += penalty
    for i in range(count):
        pivot = matrix[i][i]
        matrix[i] = [x / pivot for x in matrix[i]]
        for j in range(count):
            if j != i:
                matrix[j] = [a - matrix[j][i]*b for a, b in zip(matrix[j], matrix[i])]
    result = []
    for k, target in enumerate(targets):
        w = [row[count+k]/s for row, s in zip(matrix, scales)]
        result.append([target-sum(a*b for a, b in zip(w, centres)), *w])
    return result


def evaluate(weights, features):
    x = [1, *transform(features, len(weights[0])-1)]
    return [sum(a*b for a, b in zip(w, x)) for w in weights]


def fit(samples, count, *, size_target=True):
    scores, residuals = {}, {}
    for penalty in (0.1, 1., 4., 16., 64.):
        errors, residuals[penalty] = [], []
        # Hold out all duplicate rates for a given trend and dispersion together.
        for i in range(0, len(samples), 3):
            w = ridge(samples[:i] + samples[i+3:], count, penalty)
            for f, truth in samples[i:i+3]:
                pred = evaluate(w, f)
                diff = [a-b for a, b in zip(truth, pred)]
                residuals[penalty].append(diff)
                timing = diff[:-1] if size_target else diff
                for j in range(0, len(timing), 2):
                    for h in (1000, 10000, 100000, 400000, 1000000):
                        errors.append(abs(timing[j] + h*timing[j+1])/1e6)
        scores[penalty] = mean(errors)
    lam = min(scores, key=scores.get)
    # Use a low empirical size estimate to screen clearly oversized PGM candidates.
    # The actual allocation is still checked on deployment.
    columns = list(zip(*residuals[lam]))
    offset = min(0., sorted(columns.pop())[len(samples)//10]) if size_target else 0.
    stats = dict(penalty=lam, cv_mae_ms=scores, size_log_offset=offset,
                 mae_ns=[mean(map(abs, col)) for col in columns])
    return ridge(samples, count, lam), stats


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--training", nargs="+", required=True, type=Path)
    selection = p.add_mutually_exclusive_group()
    selection.add_argument("--fast-quartile", action="store_true", default=True,
                           help="use the fastest quarter of complete paired rounds (default)")
    selection.add_argument("--all-rounds", action="store_false", dest="fast_quartile",
                           help="use all paired training rounds for both base and RBS fits")
    p.add_argument("--output-dir", type=Path, required=True)
    args = p.parse_args()
    n = calibration_rows(args.training)
    samples = training_samples(args.training, args.fast_quartile)
    dest = args.output_dir
    dest.mkdir(parents=True, exist_ok=False)
    info = dict(training_sha256=[file_hash(f) for f in args.training], profiles=len(samples),
                repeats=8*len(args.training), rows=n, epsilon=64, features=FEATURES,
                fast_quartile=args.fast_quartile, retained=(2 if args.fast_quartile else 8)*len(args.training))
    for variant, count in (("rank", len(FEATURES)), ("basic", 3)):
        w, stats = fit(samples, count)
        path = dest / (variant + ".tsv")
        with path.open("x", encoding="ascii", newline="") as f:
            writer = csv.writer(f, delimiter="\t", lineterminator="\n")
            writer.writerow(["rank-v1", n, count, stats["size_log_offset"]])
            if n != 1_000_000:
                writer.writerow(["strides", *strides_for(n)])
            for key, row in zip(targets_for(n), w):
                writer.writerow([key, *row])
        info[variant] = dict(stats, sha256=file_hash(path))
        print(variant, stats)
    (dest/"fit.json").write_text(json.dumps(info, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
