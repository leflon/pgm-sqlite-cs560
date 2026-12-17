"""Fit an engine cost table on synthetic keys, then evaluate it on held-out SOSD snapshots."""
import argparse
from array import array
from collections import Counter
import csv
from dataclasses import dataclass
import hashlib
from itertools import permutations
import json
import math
import os
from pathlib import Path
from statistics import mean, median
import struct
import subprocess
import sys
from time import perf_counter

from run_paired_study import POINT_DATA
from run_study import ROOT
from summarize_strategy_reuse import BUDGET, CANDIDATES, ENGINES, read_case, read_csv, rows_by_key


FEATURES = ("duplicate", "local_bend", "span_skew")
PROFILES = ("linear", "quadratic", "blocks", "bursts")
PAIRED_FORMAT = "paired-v2"
TRAIN_SEED = 9050


@dataclass(frozen=True)
class Profile:
    features: tuple
    # A legacy file has one row of absolute coefficients. Paired rows use binary as zero.
    repeats: tuple

    def scores(self, horizon):
        return [median(r[2*k] + horizon * r[2*k+1] for r in self.repeats)
                for k in range(len(CANDIDATES))]


def predict(profiles, feature, horizon):
    def distance(name):
        return sum((a - b) ** 2 for a, b in zip(feature, profiles[name].features))
    nearest = min(profiles, key=distance)
    scores = profiles[nearest].scores(horizon)
    return nearest, CANDIDATES[min(range(len(scores)), key=scores.__getitem__)]


def key_at(profile, i):
    if profile == "linear":
        return 73 * i + 5
    if profile == "quadratic":
        return i * (i + 7)
    if profile == "blocks":
        # Alternate dense/sparse intervals, with a discontinuity at the next block.
        block, offset = divmod(i, 2053)
        return block * 900_001 + offset * (301 if block % 2 else 1)
    # Dense runs of eight duplicates, separated by sparse bursts of unique keys.
    block, offset = divmod(i, 613)
    return block * 701_003 + (offset // 8 if offset < 489 else 61 + (offset - 489) * 199)


def write_snapshot(path, profile, n):
    keys = array("Q", (key_at(profile, i) for i in range(n)))
    if sys.byteorder == "big":
        keys.byteswap()
    with path.open("xb") as file:
        file.write(struct.pack("<Q", n))
        keys.tofile(file)


def require(test, message):
    if not test:
        raise ValueError(message)


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_profile(directory, queries, repeats):
    stats = read_csv(directory / "key_stats.csv")
    require(len(stats) == 1, f"{directory}: expected one feature row")
    features = tuple(float(stats[0][field]) for field in FEATURES)
    require(all(0 <= v <= 1.0000001 for v in features), f"{directory}: invalid key statistics")
    observed = rows_by_key(directory / "calibration.csv", ("candidate", "repeat"))
    require(len(observed) == repeats * len(CANDIDATES), f"{directory}: training repetitions")
    costs, orders = [], []
    for rep in range(repeats):
        rows = [observed[c, str(rep)] for c in CANDIDATES]
        base = rows[0]
        require(all(int(r["seed"]) == TRAIN_SEED and int(r["cal_seed"]) == TRAIN_SEED + 2 * rep
                    and int(r["cal_queries"]) == queries and r["checksum"] == base["checksum"]
                    and r["dataset"] == base["dataset"] and r["n"] == base["n"]
                    and min(int(r["setup_ns"]), int(r["read_ns"])) >= 0 for r in rows),
                f"{directory}: unmatched training inputs")
        orders.append(tuple(int(r["cal_order"]) for r in rows))
        deltas = []
        for r in rows:
            deltas.extend((int(r["setup_ns"]) - int(base["setup_ns"]),
                           (int(r["read_ns"]) - int(base["read_ns"])) / queries))
        costs.append(tuple(deltas))
    permutations_of_three = set(permutations(range(len(CANDIDATES))))
    require(repeats > 0 and all(set(orders[i:i+6]) == permutations_of_three for i in range(0, repeats, 6)),
            f"{directory}: each six-repeat training block must include all six candidate orders")
    return Profile(features, tuple(costs))


def heldout_cells(directory, baseline, profiles, source, rows, repeats, horizons, control_name=None,
                  eval_seed=560):
    fixed, _, _ = read_case(baseline)
    metadata = rows_by_key(directory / "metadata.csv", ("repeat", "queries"))
    require(len(metadata) == len(horizons) * repeats, f"{directory}: missing metadata observations")
    if control_name:
        controls = rows_by_key(directory / "control.csv", ("repeat", "queries"))
        require(controls.keys() == metadata.keys(), f"{directory}: missing paired controls")
    order = {rep: {} for rep in range(repeats)}
    result = {}
    for h in horizons:
        by_rep = {}
        for rep in range(repeats):
            record = metadata[str(rep), str(h)]
            arms = fixed[h][rep]
            ref = arms["binary"]
            require(all(record[k] == ref[k] for k in ("dataset", "n", "seed", "eval_seed", "checksum"))
                    and record["dataset"] == source and 0 < int(record["n"]) <= rows
                    and int(record["seed"]) == eval_seed and int(record["eval_seed"]) == eval_seed + 2 * rep + 1,
                    f"{directory}/{rep}/{h}: held-out inputs or checksum differ")
            feature = [float(record[k]) for k in FEATURES]
            nearest, candidate = predict(profiles, feature, h)
            require(record["profile"] == nearest, f"{directory}/{rep}/{h}: nearest profile differs")
            chosen = candidate if int(arms[candidate]["index_bytes"]) <= BUDGET else "binary"
            require(record["requested"] == candidate and record["chosen"] == chosen
                    and int(record["index_bytes"]) == int(arms[chosen]["index_bytes"]),
                    f"{directory}/{rep}/{h}: model or index mismatch")
            timings = [int(record[k]) for k in ("decision_ns", "setup_ns", "read_ns")]
            require(min(timings) >= 0 and sum(timings) == int(record["total_ns"]),
                    f"{directory}/{rep}/{h}: timing mismatch")
            if control_name:
                control = controls[str(rep), str(h)]
                setup, read = int(control["setup_ns"]), int(control["read_ns"])
                require(all(control[k] == record[k] for k in ("checksum", "eval_seed"))
                        and control["chosen"] == control_name and min(setup, read) >= 0
                        and setup + read == int(control["total_ns"]),
                        f"{directory}/{rep}/{h}: control inputs, cost or plan mismatch")
                for arm, observed in ((record["requested"], record), ("control", control)):
                    slot = int(observed["run_order"])
                    require(slot >= 0 and order[rep].setdefault(arm, slot) == slot,
                            f"{directory}/{rep}/{h}: changed trajectory order")
                record["control"] = control
            by_rep[rep] = record, arms
        result[h] = by_rep
    if control_name:
        for rep, slots in order.items():
            require(len(set(slots.values())) == len(slots), f"{directory}/{rep}: repeated run order")
            if rep % 2:
                earlier = order[rep - 1]
                for arm in earlier.keys() & slots.keys() - {"control"}:
                    require((slots[arm] < slots["control"]) != (earlier[arm] < earlier["control"]),
                            f"{directory}/{rep}: control order was not reversed for {arm}")
    return result


def comparison(engine, scope, dataset, h, cells):
    reps = sorted(cells[0])
    def totals(get):
        return [sum(get(*cell[rep]) for cell in cells) for rep in reps]
    durations = {c: totals(lambda row, arms: int(arms[c]["total_ns"])) for c in CANDIDATES}
    eligible = [c for c in CANDIDATES if all(int(arms[c]["index_bytes"]) <= BUDGET
                for cell in cells for _, arms in cell.values())]
    best = min(eligible, key=lambda c: mean(durations[c]))
    fixed = durations[best]
    def get_field(field):
        return totals(lambda m, _: int(m[field]))
    direct, decision = get_field("total_ns"), get_field("decision_ns")
    chosen = totals(lambda m, arms: int(arms[m["chosen"]]["total_ns"]))
    # Replays are comparable only when no attempted, over-budget build was discarded.
    fallback = sum(m["requested"] != m["chosen"] for cell in cells for m, _ in cell.values())
    counts = Counter(m["chosen"] for cell in cells for m, _ in cell.values())
    votes = Counter(m["profile"] for cell in cells for m, _ in cell.values())
    replay = [arm + cost for arm, cost in zip(chosen, decision)]
    row = dict(engine=engine, scope=scope, dataset=dataset, queries=h, deployments=len(cells),
                repeats=len(reps), best_fixed=best, fixed_ms=mean(fixed)/1e6,
                **{c+"_ms": mean(v)/1e6 for c, v in durations.items()},
                chosen_fixed_ms=mean(chosen)/1e6, decision_ms=mean(decision)/1e6,
                setup_ms=mean(get_field("setup_ns"))/1e6, read_ms=mean(get_field("read_ns"))/1e6,
                direct_ms=mean(direct)/1e6, direct_slower_pct=100*(mean(direct)/mean(fixed)-1),
                direct_wins=sum(t < b for t, b in zip(direct, fixed)), fallbacks=fallback,
                replay_ms="" if fallback else mean(replay)/1e6,
                replay_slower_pct="" if fallback else 100*(mean(replay)/mean(fixed)-1),
                replay_wins="" if fallback else sum(t < b for t, b in zip(replay, fixed)),
                **{"chose_"+c: counts[c] for c in CANDIDATES},
                selected_profiles=" ".join(f"{p}={v}" for p, v in sorted(votes.items())))
    control = cells[0][reps[0]][0].get("control")
    if control:
        paired = totals(lambda m, _: int(m["control"]["total_ns"]))
        row.update(control_name=control["chosen"], paired_control_ms=mean(paired) / 1e6,
                   paired_direct_pct=100 * (mean(direct) / mean(paired) - 1),
                   paired_wins=sum(t < b for t, b in zip(direct, paired)),
                   paired_savings_ms_by_rep=json.dumps([(b - t) / 1e6 for t, b in zip(direct, paired)]))
    return row


def load_frozen_model(model, expected_profiles=PROFILES):
    lines = [line.split() for line in model.read_text(encoding="ascii").splitlines()]
    require(lines and all(lines), f"{model}: empty metadata model or profile")
    paired = lines[0][0] == PAIRED_FORMAT
    n = 1
    if paired:
        header = lines.pop(0)
        require(len(header) == 2, f"{model}: invalid paired metadata header")
        n = int(header[1])
        require(n > 0 and n % 6 == 0, f"{model}: invalid paired repeat count")
    profiles = {}
    for name, *fields in lines:
        require(name != PAIRED_FORMAT and name not in profiles, f"{model}: invalid or duplicate profile")
        values = tuple(map(float, fields))
        require(len(values) == 3 + (4*n if paired else 6) and all(map(math.isfinite, values))
                and all(0 <= v <= 1.0000001 for v in values[:3]), f"{model}: invalid profile {name}")
        if paired:
            rows = tuple((0, 0, *values[i:i+4]) for i in range(3, len(values), 4))
        else:
            require(min(values[3:]) >= 0, f"{model}: invalid absolute costs")
            rows = (values[3:],)
        profiles[name] = Profile(values[:3], rows)
    require(profiles and (expected_profiles is None or list(profiles) == list(expected_profiles)),
            f"{model}: unrecognized set of profiles")
    return profiles


def write_model(path, profiles):
    n = len(next(iter(profiles.values())).repeats)
    with path.open("x", encoding="ascii", newline="\n") as out:
        print(PAIRED_FORMAT, n, sep="\t", file=out)
        for name, p in profiles.items():
            require(len(p.repeats) == n, "profile repeat counts differ")
            deltas = (v for row in p.repeats for v in row[2:])
            print(name, *p.features, *deltas, sep="\t", file=out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", required=True, choices=ENGINES)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--base-root", type=Path, help="existing fixed trials for the evaluation workload")
    parser.add_argument("--results-root", type=Path, required=True)
    parser.add_argument("--reuse-model", type=Path, help="copy frozen model from a published run of this engine")
    parser.add_argument("--train-only", action="store_true", help="publish synthetic training and model only")
    parser.add_argument("--control", choices=CANDIDATES, help="prespecified fixed candidate for the paired control")
    parser.add_argument("--rows", type=int, default=1_000_000)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--training-repeats", type=int, help="balanced training repeats (default 12 for a new fit)")
    parser.add_argument("--eval-seed", "--seed", type=int, default=560)
    parser.add_argument("--training-queries", type=int, default=4096)
    parser.add_argument("--horizons", default="1000,10000,100000,400000,1000000")
    args = parser.parse_args()
    if not args.train_only and args.base_root is None:
        parser.error("--base-root is required for evaluation")
    if args.train_only and (args.control or args.reuse_model):
        parser.error("--train-only trains a new model without a fixed control")
    if args.training_repeats is not None and args.training_repeats <= 0:
        parser.error("--training-repeats must be positive")
    if not args.reuse_model and args.training_repeats is not None and args.training_repeats % 6:
        parser.error("--training-repeats must be a multiple of six for a new fit")
    if args.eval_seed < 0 or args.eval_seed + 2 * args.repeats - 1 > 2**64 - 1:
        parser.error("evaluation seeds are outside uint64 range")
    horizons = list(map(int, args.horizons.split(",")))
    require(horizons == sorted(set(horizons)) and min(horizons + [args.rows, args.repeats, args.training_queries]) > 0,
            "expected positive counts and strictly increasing horizons")
    root = args.results_root.resolve()
    stage = root.with_name(root.name + ".partial")
    require(not (root.exists() or stage.exists()), f"choose a fresh results directory: {root}")
    name = "reuse_" + args.engine + (".exe" if os.name == "nt" else "")
    exe = next((d/name for d in (args.build_dir, args.build_dir/"Release") if (d/name).is_file()), None)
    require(exe is not None, f"missing {name} in {args.build_dir}")
    exe = exe.resolve()
    env = os.environ.copy()
    manifest = dict(engine=args.engine, exe_sha256=file_hash(exe), rows=args.rows, repeats=args.repeats,
                    train_seed=TRAIN_SEED, eval_seed=args.eval_seed, training_queries=args.training_queries,
                    training_repeats=args.training_repeats or 12, training_format=PAIRED_FORMAT,
                    horizons=horizons, datasets=POINT_DATA, training_seconds={}, eval_seconds={},
                    training_input_sha256={}, train_only=args.train_only)
    if not args.train_only:
        base_manifest = json.loads((args.base_root / "run.json").read_text(encoding="utf-8"))
        opts = base_manifest["options"]
        protocol = dict(zip(opts[::2], opts[1::2]))
        require(args.engine in base_manifest["sha256"] and base_manifest["datasets"] == POINT_DATA
                and int(protocol["--rows"]) == args.rows and int(protocol["--seed"]) == args.eval_seed
                and int(protocol["--repeats"]) >= args.repeats
                and set(horizons) <= set(map(int, protocol["--horizons"].split(","))),
                "base trials do not cover the requested engine, rows, seeds, repetitions or horizons")
        control_name = args.control
        manifest["control_source"] = "explicit" if control_name else "base_portfolio"
        if not control_name:
            base_summary = args.base_root / "reuse_summary.csv"
            previous = [r for r in read_csv(base_summary) if r["scope"] == "portfolio" and r["engine"] == args.engine]
            require(len(previous) == 1 and previous[0]["best_fixed"] in CANDIDATES,
                    "expected one previous engine portfolio winner for the paired control")
            control_name = previous[0]["best_fixed"]
            manifest["control_selection_summary_sha256"] = file_hash(base_summary)
        manifest.update(base_root=os.path.relpath(args.base_root.resolve(), ROOT), control_name=control_name)
    if args.engine == "postgres":
        lib = Path(env.get("PGM_POSTGRES_MODULE", exe.with_name("pgm_reuse_backend" +
                   (".dll" if os.name == "nt" else ".so")))).resolve()
        env["PGM_POSTGRES_MODULE"] = str(lib)
        manifest["module_sha256"] = file_hash(lib)
    stage.mkdir(parents=True)
    def run(cwd, repeats, *flags):
        start = perf_counter()
        subprocess.run([exe, *flags, "--rows", str(args.rows), "--repeats", str(repeats)],
                       cwd=cwd, env=env, check=True)
        return perf_counter() - start
    model = stage / "model.tsv"
    if args.reuse_model:
        origin = args.reuse_model.resolve()
        prior = json.loads((origin / "run.json").read_text(encoding="utf-8"))
        training_repeats = prior.get("training_repeats", prior["repeats"])
        require(all(prior[k] == manifest[k] for k in ("engine", "rows", "train_seed", "training_queries"))
                and args.training_repeats in (None, training_repeats),
                "frozen model training protocol differs")
        manifest["training_repeats"] = training_repeats
        manifest["training_format"] = prior.get("training_format", "absolute-v1")
        model.write_bytes((origin / "model.tsv").read_bytes())
        require(file_hash(model) == prior["model_sha256"], "frozen model hash differs from published run")
        manifest.update({k: prior[k] for k in ("training_seconds", "training_input_sha256", "training_wall_seconds")})
        manifest["training_origin"] = os.path.relpath(origin, ROOT)
        manifest["training_manifest_sha256"] = file_hash(origin / "run.json")
    else:
        start_train = perf_counter()
        (stage / "inputs").mkdir()
        profiles = {}
        for profile in PROFILES:
            src = Path("inputs") / (profile + ".bin")
            directory = stage / "training" / profile
            write_snapshot(stage / src, profile, args.rows)
            manifest["training_input_sha256"][profile] = file_hash(stage / src)
            manifest["training_seconds"][profile] = run(stage, manifest["training_repeats"], "--source", src.as_posix(),
                "--seed", str(TRAIN_SEED), "--horizons", "1", "--calibration-queries", str(args.training_queries),
                "--record-key-stats", "1", "--balanced-calibration", "1", "--output-dir", directory)
            profiles[profile] = load_profile(directory, args.training_queries, manifest["training_repeats"])
        write_model(model, profiles)
        manifest["training_wall_seconds"] = perf_counter() - start_train
    profiles = load_frozen_model(model)
    manifest["model_sha256"] = file_hash(model)
    (stage/"run.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    if args.train_only:
        stage.rename(root)
        print(f"Verified balanced training and froze {len(profiles)} profiles in {root}")
        return
    measurements = {}
    for dataset, source in POINT_DATA.items():
        directory = stage / dataset / args.engine
        manifest["eval_seconds"][dataset] = run(ROOT, args.repeats, "--source", source, "--seed", str(args.eval_seed),
            "--horizons", args.horizons, "--metadata-model", model,
            "--metadata-control", control_name, "--output-dir", directory)
        measurements[dataset] = heldout_cells(directory, args.base_root/dataset/args.engine, profiles,
                                               source, args.rows, args.repeats, horizons, control_name, args.eval_seed)
    summary = [comparison(args.engine, "case", d, h, [cells[h]])
               for d, cells in measurements.items() for h in horizons]
    for h in horizons:
        summary.append(comparison(args.engine, "horizon", "all", h, [cells[h] for cells in measurements.values()]))
    summary.append(comparison(args.engine, "portfolio", "all", "all", [
        cells[h] for cells in measurements.values() for h in horizons]))
    with (stage/"summary.csv").open("x", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=list(summary[0]) + ["training_wall_seconds"])
        writer.writeheader()
        writer.writerows(dict(row, training_wall_seconds=manifest["training_wall_seconds"]) for row in summary)
    (stage/"run.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    stage.rename(root)
    print(f"Verified metadata decisions and held-out point lookup results in {root}")


if __name__ == "__main__":
    main()
