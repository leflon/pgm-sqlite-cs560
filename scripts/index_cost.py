#!/usr/bin/env python3
"""Choose a virtual-table search strategy from a benchmark, session or highway trace profile."""

import argparse
import csv
import json
import math
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Cost:
    name: str
    index_bytes: int
    setup: float
    point: float
    scan: float

    def total(self, points, ranges):
        return self.setup + self.point * points + self.scan * ranges


def crossing(candidate, binary, fraction):
    """Integer query counts at which candidate costs no more than binary at this mix."""
    extra = candidate.setup - binary.setup
    saved = (binary.point - candidate.point) * (1 - fraction) + (binary.scan - candidate.scan) * fraction
    if saved > 0:
        return f"from {max(0, math.ceil(extra / saved))}"
    if saved < 0 and extra <= 0:
        return f"through {math.floor(extra / saved)}"
    return "all" if saved == 0 and extra <= 0 else "never"


def profiles(path, dataset):
    with path.open(encoding="utf-8-sig", newline="") as source:
        rows = list(csv.DictReader(line for line in source if not line.startswith("#")))
    names = {r["dataset"] for r in rows if r["setup_name"] == "binary"}
    if dataset is None and len(names) == 1:
        dataset = next(iter(names))
    elif dataset not in names:
        raise ValueError("select one dataset containing binary with --dataset: " + ", ".join(sorted(names)))
    rows = [r for r in rows if r["dataset"] == dataset and
            (r["setup_name"] == "binary" or r["setup_name"].startswith(("pgm_eps", "sparse_stride")))]
    if len({r["n"] for r in rows}) != 1:
        raise ValueError("input mixes dataset sizes")
    live = "phase" in rows[0]
    trace = "calibration_wall_ns" in rows[0]
    if trace and len({(r["order"], r["seed"], r["budget_bytes"], r["calibration_queries"],
                      r["heldout_queries"]) for r in rows}) != 1:
        raise ValueError("use one highway trace split, order and budget at a time")
    run = {}
    metadata = path.with_name("metadata.json")
    if not (live or trace) and metadata.exists():
        run = json.loads(metadata.read_text(encoding="utf-8"))["run"]
    groups = defaultdict(list)
    heldout = defaultdict(list)
    for r in rows:
        name = r["setup_name"]
        if trace:
            if r["eligible"] == "1":
                calibration_queries = int(r["calibration_queries"])
                if calibration_queries <= 0:
                    raise ValueError("trace needs a positive calibration count")
                groups[name].append((int(r["index_bytes"]), int(r["train_setup_ns"]),
                                     int(r["train_read_ns"]) / calibration_queries, 0))
                heldout[(int(r["heldout_queries"]), 0, name)].append(int(r["heldout_total_ns"]))
            continue
        if live and r["phase"] == "heldout":
            heldout[(int(r["point_queries"]), int(r["range_queries"]), name)].append(int(r["total_ns"]))
            continue
        if live and r["phase"] != "calibration":
            raise ValueError("unknown session phase: " + r["phase"])
        def mean(workload):
            count = int(r[workload + "_queries"]) if live else run.get(workload + "_queries")
            if count is None:
                return float(r[workload + "_mean_ns"])
            if count == 0:
                raise ValueError("calibration needs measured point and range queries")
            return int(r[workload + "_total_ns"]) / count
        setup = float(r["setup_ns"] if live else r["build_time_ns"])
        groups[name].append((int(r["index_bytes"]), setup, mean("point"), mean("range")))
    costs = {}
    for name, values in groups.items():
        sizes, setups, points, ranges = zip(*values)
        if len(set(sizes)) != 1 or (not (live or trace) and len(values) != 1):
            raise ValueError("inconsistent or duplicate calibration for " + name)
        if min(sizes) < 0 or any(not math.isfinite(x) or x < 0 for v in values for x in v):
            raise ValueError("invalid measurement for " + name)
        med = statistics.median
        costs[name] = Cost(name, sizes[0], med(setups), med(points), med(ranges))
    if "binary" not in costs:
        raise ValueError("missing binary calibration")
    return dataset, costs, heldout, (rows if trace else [])


def report_trace_trials(rows):
    applied = {r["repeat"]: r for r in rows if r["selected"] == "1"}
    binary = {r["repeat"]: int(r["heldout_total_ns"]) for r in rows if r["setup_name"] == "binary"}
    if not applied or applied.keys() != binary.keys():
        raise ValueError("missing applied policy or fixed binary measurement")
    totals = {i: int(r["policy_total_ns"]) for i, r in applied.items()}
    calibration = [int(r["calibration_wall_ns"]) for r in applied.values()]
    print(f"one_shot_trials={len(applied)}  wins_vs_fixed_binary={sum(totals[i] < binary[i] for i in applied)}"
          f"  calibration_median_ms={statistics.median(calibration) / 1e6:.4f}"
          f"  policy_median_ms={statistics.median(totals.values()) / 1e6:.4f}"
          f"  fixed_binary_median_ms={statistics.median(binary.values()) / 1e6:.4f}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv", type=Path, help="one summary.csv, cost_sessions.csv or trace.csv")
    parser.add_argument("--budget-bytes", type=int, required=True, help="additional index storage")
    parser.add_argument("--queries", type=int, help="total queries, defaults to the held-out mix")
    parser.add_argument("--range-share", type=float, help="fraction of range queries, 0 to 1")
    parser.add_argument("--dataset", help="dataset field if the summary contains multiple binary setups")
    args = parser.parse_args()
    try:
        dataset, costs, heldout, trace = profiles(args.csv, args.dataset)
        if args.budget_bytes < 0:
            raise ValueError("budget must be nonnegative")
        if trace and (args.budget_bytes != int(trace[0]["budget_bytes"]) or args.range_share not in (None, 0)):
            raise ValueError("trace profiles cover point lookups at their recorded budget")
        if trace and args.queries is not None and args.queries < 0:
            raise ValueError("queries must be nonnegative")
        if trace and not int(trace[0]["calibration_wall_ns"]):
            print("selected=binary  calibration_skipped=sole_feasible_candidate")
            if args.queries in (None, int(trace[0]["heldout_queries"])):
                report_trace_trials(trace)
            return
        if args.queries is None:
            mixes = {(p, r) for p, r, _ in heldout}
            if len(mixes) != 1 or (args.range_share is not None and not trace):
                raise ValueError("provide --queries and optionally --range-share")
            points, ranges = mixes.pop()
        else:
            share = args.range_share if args.range_share is not None else 0
            if args.queries < 0 or not 0 <= share <= 1:
                raise ValueError("queries must be nonnegative and range share must be in [0,1]")
            ranges = round(args.queries * share)
            points = args.queries - ranges
        feasible = [c for c in costs.values() if c.index_bytes <= args.budget_bytes]
        feasible.sort(key=lambda c: (c.total(points, ranges), c.index_bytes, c.name))
        if not feasible:
            raise ValueError("no candidate fits the budget")
        choice = feasible[0]
        print(f"{dataset}  points={points}  ranges={ranges}  budget={args.budget_bytes} B")
        print(f"selected={choice.name}")
        writer = csv.writer(sys.stdout, lineterminator="\n")
        writer.writerow(["setup", "index_bytes", "predicted_ms", "break_even_vs_binary", "heldout_median_ms"])
        observed = {}
        for c in feasible:
            times = heldout.get((points, ranges, c.name), [])
            if times:
                observed[c.name] = statistics.median(times)
            threshold = (crossing(c, costs["binary"], ranges / (points + ranges))
                         if c.name != "binary" and points + ranges else "")
            writer.writerow([c.name, c.index_bytes, f"{c.total(points, ranges) / 1e6:.4f}", threshold,
                             f"{observed[c.name] / 1e6:.4f}" if times else ""])
        if len(observed) == len(feasible):
            fastest = min(observed, key=observed.get)
            print(f"heldout_fastest={fastest}  selected_minus_fastest_ms="
                  f"{(observed[choice.name] - observed[fastest]) / 1e6:.4f}")
            if trace:
                report_trace_trials(trace)
    except (ValueError, KeyError, OSError) as error:
        parser.exit(2, f"error: {error}\n")


if __name__ == "__main__":
    main()
