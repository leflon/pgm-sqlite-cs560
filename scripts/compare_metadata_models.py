"""Measure two frozen metadata estimators and a fixed index on identical held-out keys."""
import argparse
from collections import Counter
import csv
from itertools import permutations
import json
import math
import os
from pathlib import Path
import platform
import shutil
from statistics import mean
import subprocess

from run_metadata_study import FEATURES, file_hash, load_frozen_model, predict, require
from run_paired_study import POINT_DATA
from run_study import ROOT
from summarize_strategy_reuse import BUDGET, CANDIDATES, ENGINES, read_csv, rows_by_key


MODELS = ("previous", "corrected")
POLICIES = (*MODELS, "fixed")


def load_model(directory, engine, rows):
    manifest = json.loads((directory / "run.json").read_text(encoding="utf-8"))
    model = directory / "model.tsv"
    require(manifest["engine"] == engine and manifest["rows"] == rows, f"{directory}: incompatible engine or row count")
    require(file_hash(model) == manifest["model_sha256"], f"{directory}: frozen model hash differs")
    return manifest, load_frozen_model(model)


def read_case(directory, args, source, horizons, models):
    raw = rows_by_key(directory / "comparison.csv", ("repeat", "queries", "policy"))
    candidates = rows_by_key(directory / "candidates.csv", ("repeat", "queries", "arm"))
    stats = read_csv(directory / "key_stats.csv")
    require(len(stats) == 1, f"{directory}: expected one key profile")
    features = [float(stats[0][k]) for k in FEATURES]
    require(all(math.isfinite(x) for x in features), f"{directory}: invalid key statistics")
    require(len(raw) == len(horizons) * args.repeats * len(POLICIES), f"{directory}: incomplete measurements")
    require(len(candidates) == len(horizons) * args.repeats * len(CANDIDATES),
            f"{directory}: incomplete fixed-candidate measurements")
    cases = {h: {} for h in horizons}
    orders = []
    for rep in range(args.repeats):
        trajectory_slots = {}
        trajectory_costs = {}
        candidate_costs = {}
        for h in horizons:
            group = {p: raw[str(rep), str(h), p] for p in POLICIES}
            reference = group["fixed"]
            # Each native trajectory also checks every block against the source-array matches.
            require(len({r["checksum"] for r in group.values()}) == 1 and
                    len({r["n"] for r in group.values()}) == 1, f"{directory}: mismatched keys/results")
            by_requested = {}
            for policy, r in group.items():
                require(r["dataset"] == source and 0 < int(r["n"]) <= args.rows and
                        int(r["seed"]) == args.seed and int(r["eval_seed"]) == args.seed + 2 * rep + 1,
                        f"{directory}/{rep}/{h}: different evaluation input")
                expected = args.control
                if policy in models:
                    profile, expected = predict(models[policy], features, h)
                    require(r["profile"] == profile, f"{directory}/{policy}: unexpected cost profile")
                require(r["requested"] == expected and r["chosen"] in (expected, "binary") and
                        0 <= int(r["index_bytes"]) <= BUDGET and
                        (int(r["index_bytes"]) == 0) == (r["chosen"] == "binary"),
                        f"{directory}/{policy}: invalid deployment")
                setup, read, decision = (int(r[k]) for k in ("setup_ns", "read_ns", "decision_ns"))
                require(min(setup, read, decision) >= 0 and int(r["total_ns"]) == setup + read + decision,
                        f"{directory}/{policy}: inconsistent total")
                slot = int(r["run_order"])
                require(0 <= slot < len(CANDIDATES) and trajectory_slots.setdefault(expected, slot) == slot,
                        f"{directory}: changed trajectory order")
                shared = (setup, read, r["chosen"], r["index_bytes"])
                require(by_requested.setdefault(expected, shared) == shared,
                        f"{directory}: different costs for the same measured path")
            for requested, current in by_requested.items():
                if requested in trajectory_costs:
                    old = trajectory_costs[requested]
                    require(old[0] == current[0] and old[1] <= current[1] and old[2:] == current[2:],
                            f"{directory}: path setup or cumulative read timing changed")
                trajectory_costs[requested] = current
            require(reference["chosen"] == args.control and int(reference["decision_ns"]) == 0,
                    f"{directory}: fixed control changed or paid for selection")
            eligible = {}
            for arm in CANDIDATES:
                r = candidates[str(rep), str(h), arm]
                slot, size, setup, read, total = (int(r[k]) for k in
                    ("run_order", "index_bytes", "setup_ns", "read_ns", "total_ns"))
                require(all(r[k] == reference[k] for k in ("dataset", "n", "seed", "eval_seed", "checksum")) and
                        0 <= slot < len(CANDIDATES) and trajectory_slots.setdefault(arm, slot) == slot and
                        min(size, setup, read) >= 0 and (size == 0) == (arm == "binary") and setup + read == total,
                        f"{directory}: invalid candidate path for {arm}")
                if arm in candidate_costs:
                    before = candidate_costs[arm]
                    require(before[:2] == (size, setup) and before[2] <= read, f"{directory}: changed path for {arm}")
                candidate_costs[arm] = size, setup, read
                if size <= BUDGET:
                    eligible[arm] = total
                    if arm in by_requested:
                        require(by_requested[arm] == (setup, read, arm, r["index_bytes"]),
                                f"{directory}: policy did not use measured {arm} costs")
                elif arm in by_requested:
                    require(by_requested[arm][2] == "binary", f"{directory}: no fallback for {arm}")
            group["eligible_ns"] = eligible
            cases[h][rep] = group
        require(len(set(trajectory_slots.values())) == len(trajectory_slots), f"{directory}: reused trajectory slot")
        orders.append(trajectory_slots)
    # A complete six-repeat block must balance all three measured candidates.
    full_orders = list(permutations(CANDIDATES))
    for start in range(0, len(orders) - len(full_orders) + 1, len(full_orders)):
        block = orders[start:start + len(full_orders)]
        used = [c for c in CANDIDATES if c in block[0]]
        require(all(set(order) == set(used) for order in block), f"{directory}: inconsistent requested paths")
        observed = Counter(tuple(order[c] for c in used) for order in block)
        expected = Counter(tuple(order.index(c) for c in used) for order in full_orders)
        require(observed == expected, f"{directory}: unbalanced path order")
    return cases


def summarize(engine, scope, dataset, horizon, cells):
    reps = sorted(cells[0])
    def totals(policy, field):
        return [sum(int(cell[r][policy][field]) for cell in cells) for r in reps]
    times = {p: totals(p, "total_ns") for p in POLICIES}
    old, new, fixed = (times[p] for p in POLICIES)
    avg_ns = {p: mean(v) for p, v in times.items()}
    # Pick one fixed winner per condition after averaging all its repeats.
    means = [{arm: mean(g["eligible_ns"][arm] for g in cell.values()) for arm in CANDIDATES
              if all(arm in g["eligible_ns"] for g in cell.values())} for cell in cells]
    oracle = sum(min(m.values()) for m in means)
    control = cells[0][reps[0]]["fixed"]["chosen"]
    row = dict(engine=engine, scope=scope, dataset=dataset, queries=horizon, deployments=len(cells),
               repeats=len(reps), control=control, previous_ms=avg_ns["previous"] / 1e6,
               corrected_ms=avg_ns["corrected"] / 1e6, fixed_ms=avg_ns["fixed"] / 1e6,
               corrected_vs_previous_pct=100 * (avg_ns["corrected"] / avg_ns["previous"] - 1),
               previous_vs_fixed_pct=100 * (avg_ns["previous"] / avg_ns["fixed"] - 1),
               corrected_vs_fixed_pct=100 * (avg_ns["corrected"] / avg_ns["fixed"] - 1),
               corrected_beats_previous=sum(n < o for n, o in zip(new, old)),
               corrected_ties_previous=sum(n == o for n, o in zip(new, old)),
               corrected_beats_fixed=sum(n < f for n, f in zip(new, fixed)),
               corrected_ties_fixed=sum(n == f for n, f in zip(new, fixed)),
               changed_choices=sum(g["previous"]["chosen"] != g["corrected"]["chosen"]
                                   for cell in cells for g in cell.values()))
    row["oracle_ms"] = oracle / 1e6
    for arm in CANDIDATES:
        row[f"{arm}_ms"] = sum(m[arm] for m in means) / 1e6 if all(arm in m for m in means) else ""
    for policy in MODELS:
        row[f"{policy}_regret_pct"] = 100 * (avg_ns[policy] / oracle - 1)
        fees = totals(policy, "decision_ns")
        row[f"{policy}_decision_us_per_deployment"] = mean(fees) / (1000 * len(cells))
        row[f"{policy}_path_ms"] = (avg_ns[policy] - mean(fees)) / 1e6
        votes = Counter(g[policy]["chosen"] for cell in cells for g in cell.values())
        row.update({f"{policy}_{c}": votes[c] for c in CANDIDATES})
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", required=True, choices=ENGINES)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--old-root", type=Path, required=True)
    parser.add_argument("--new-root", type=Path, required=True)
    parser.add_argument("--results-root", type=Path, required=True)
    parser.add_argument("--control", required=True, choices=CANDIDATES, help="fixed candidate chosen before evaluation")
    parser.add_argument("--rows", type=int, default=1_000_000)
    parser.add_argument("--seed", type=int, default=12000)
    parser.add_argument("--repeats", type=int, default=6)
    parser.add_argument("--horizons", default="1000,10000,100000,400000,1000000")
    args = parser.parse_args()
    horizons = list(map(int, args.horizons.split(",")))
    require(args.seed >= 0 and horizons == sorted(set(horizons)) and
            min(args.rows, args.repeats, *horizons) > 0, "invalid seed, counts, or horizon schedule")
    root = args.results_root.resolve()
    stage = root.with_name(root.name + ".partial")
    require(not (root.exists() or stage.exists()), f"choose a fresh results directory: {root}")
    binary = "reuse_" + args.engine + (".exe" if os.name == "nt" else "")
    exe = next((p / binary for p in (args.build_dir, args.build_dir / "Release") if (p / binary).is_file()), None)
    require(exe is not None, f"{args.build_dir}: missing {binary}")
    exe = exe.resolve()
    roots = dict(previous=args.old_root.resolve(), corrected=args.new_root.resolve())
    manifests, models = {}, {}
    for p, origin in roots.items():
        manifests[p], models[p] = load_model(origin, args.engine, args.rows)
        m = manifests[p]
        train_seeds = {m["train_seed"] + 2*i for i in range(m.get("training_repeats", m["repeats"]))}
        eval_seeds = {args.seed + 2*i + 1 for i in range(args.repeats)}
        require(train_seeds.isdisjoint(eval_seeds), f"{p}: evaluation reuses training probe seeds")
    require(manifests["previous"]["training_input_sha256"] == manifests["corrected"]["training_input_sha256"],
            "training snapshots differ between the two fitted models")
    manifest = dict(engine=args.engine, rows=args.rows, seed=args.seed, repeats=args.repeats, horizons=horizons,
                    platform=platform.platform(), cpu=platform.processor(),
                    control=args.control, datasets=POINT_DATA, exe_sha256=file_hash(exe),
                    model_origins={p: os.path.relpath(origin, ROOT) for p, origin in roots.items()},
                    model_sha256={p: m["model_sha256"] for p, m in manifests.items()})
    env = os.environ.copy()
    if args.engine == "postgres":
        module = Path(env.get("PGM_POSTGRES_MODULE", exe.with_name("pgm_reuse_backend" +
                          (".dll" if os.name == "nt" else ".so")))).resolve()
        env["PGM_POSTGRES_MODULE"] = str(module)
        manifest["module_sha256"] = file_hash(module)
        manifest["server"] = subprocess.check_output([exe, "--server-version"], env=env, text=True).strip()
    stage.mkdir(parents=True)
    for p, origin in roots.items():
        shutil.copyfile(origin / "model.tsv", stage / f"{p}.tsv")
        require(file_hash(stage / f"{p}.tsv") == manifest["model_sha256"][p], "model changed before evaluation")
    (stage / "run.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    cases = {}
    for d, source in POINT_DATA.items():
        directory = stage / d / args.engine
        subprocess.run([exe, "--rows", str(args.rows), "--seed", str(args.seed), "--repeats", str(args.repeats),
                        "--horizons", args.horizons, "--source", source, "--metadata-model", stage / "corrected.tsv",
                        "--compare-metadata", stage / "previous.tsv", "--metadata-control", args.control,
                        "--record-key-stats", "1", "--output-dir", directory], check=True, cwd=ROOT, env=env)
        cases[d] = read_case(directory, args, source, horizons, models)
    summary = [summarize(args.engine, "case", d, h, [cells[h]]) for d, cells in cases.items() for h in horizons]
    for h in horizons:
        summary.append(summarize(args.engine, "horizon", "all", h, [cells[h] for cells in cases.values()]))
    summary.append(summarize(args.engine, "portfolio", "all", "all", [cells[h] for cells in cases.values() for h in horizons]))
    with (stage / "summary.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=summary[0])
        writer.writeheader()
        writer.writerows(summary)
    stage.rename(root)
    print(f"Verified {args.engine} estimator comparison in {root}")


if __name__ == "__main__":
    main()
