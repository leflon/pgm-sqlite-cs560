"""Validate the paired-study protocol and write engine-level summaries from the raw trials."""
import argparse
import csv
from collections import defaultdict
from pathlib import Path
from statistics import median

from run_paired_study import workloads


ENGINES = ("sqlite", "duckdb")
BINARY = "binary"
PGM = "pgm_eps64"


def read_pairs(root, case, filename, common_fields):
    tables = []
    for engine in ENGINES:
        with (root / case / engine / filename).open(encoding="utf-8", newline="") as stream:
            tables.append(list(csv.DictReader(stream)))
    if not tables[0] or len(tables[0]) != len(tables[1]):
        raise ValueError(f"{case}: missing or unequal trial counts")
    for line, (left, right) in enumerate(zip(*tables), 2):
        for field in common_fields:
            if left[field] != right[field]:
                raise ValueError(f"{case}, row {line}: engines disagree on {field}")
    return zip(ENGINES, tables)


def options(args, flag):
    return [args[i + 1] for i, arg in enumerate(args) if arg == flag]


def median_ms(values):
    return median(values) / 1_000_000


def summarize_cost(root, case, args):
    def counts(flag):
        return [tuple(map(int, value.split(","))) for value in options(args, flag)]

    expected = {("heldout", p, r) for p, r in counts("--session")}
    expected.update(("calibration", p, r) for p, r in counts("--calibration-session"))
    repeats = int(options(args, "--repeats")[0])
    base_seed = int(options(args, "--seed")[0])
    keys = {BINARY, PGM, "btree", "native_index"} if "--reference-candidates" in args else {
        BINARY, PGM, "sparse_stride" + options(args, "--sparse-stride")[0]}
    profiled = case.startswith("seek/")
    fields = "dataset n phase repeat seed setup_name index_bytes point_queries range_queries checksum".split()
    for engine, rows in read_pairs(root, case, "cost_sessions.csv", fields):
        groups = defaultdict(lambda: defaultdict(dict))
        sizes = {}
        for row in rows:
            phase, rep, name = row["phase"], int(row["repeat"]), row["setup_name"]
            points, ranges = int(row["point_queries"]), int(row["range_queries"])
            trials = groups[phase, points, ranges][rep]
            if (name not in keys or name in trials or row["dataset"] != options(args, "--source")[0]
                    or int(row["n"]) != int(options(args, "--n")[0])
                    or int(row["seed"]) != base_seed + 4 * rep + (2 if phase == "heldout" else 0)):
                raise ValueError(f"{case}/{engine}: unexpected data, seed or candidate: {row}")
            size = row["index_bytes"]
            if (size != sizes.setdefault(name, size) or (name == "native_index") != (size == "")
                    or (size and int(size) < 0)):
                raise ValueError(f"{case}/{engine}: unexpected index size for {name}")
            if not 0 <= int(row["build_time_ns"]) <= int(row["setup_ns"]) <= int(row["total_ns"]):
                raise ValueError(f"{case}/{engine}: invalid timing")
            if profiled != ("seek_ns" in row):
                raise ValueError(f"{case}/{engine}: unexpected profiling configuration")
            if profiled and (int(row["seek_calls"]) != points + ranges or
                             not 0 <= int(row["seek_ns"]) <= int(row["total_ns"]) - int(row["setup_ns"])):
                raise ValueError(f"{case}/{engine}: invalid seek count or timer")
            trials[name] = row
        if set(groups) != expected:
            raise ValueError(f"{case}/{engine}: missing or unexpected session sizes")
        for (phase, points, ranges), trials in groups.items():
            if set(trials) != set(range(repeats)) or any(
                set(trial) != keys or len({r["checksum"] for r in trial.values()}) != 1
                for trial in trials.values()
            ):
                raise ValueError(f"{case}/{engine}: incomplete trial or result checksum mismatch")
            if phase != "heldout":
                continue
            for name in sorted(keys):
                observations = [trial[name] for trial in trials.values()]
                delta = [int(trial[BINARY]["total_ns"]) - int(trial[name]["total_ns"]) for trial in trials.values()]
                read_ns = [int(r["total_ns"]) - int(r["setup_ns"]) for r in observations]
                read_delta = [int(trial[BINARY]["total_ns"]) - int(trial[BINARY]["setup_ns"]) - ns
                              for trial, ns in zip(trials.values(), read_ns)]
                yield dict(case=case, engine=engine, n=observations[0]["n"], points=points, ranges=ranges,
                           repeats=repeats, strategy=name, index_bytes=sizes[name],
                           build_ms=median_ms([int(r["build_time_ns"]) for r in observations]),
                           setup_ms=median_ms([int(r["setup_ns"]) for r in observations]),
                           read_ms=median_ms(read_ns), total_ms=median_ms([int(r["total_ns"]) for r in observations]),
                           paired_saving_vs_binary_ms=median_ms(delta),
                           wins_vs_binary=sum(x > 0 for x in delta), read_wins_vs_binary=sum(x > 0 for x in read_delta),
                           seek_ns_per_query=(median(int(r["seek_ns"]) / (points + ranges) for r in observations)
                                              if profiled else ""),
                           seek_wins_vs_binary=(sum(int(trial[name]["seek_ns"]) < int(trial[BINARY]["seek_ns"])
                                                    for trial in trials.values()) if profiled else ""))


def summarize_trace(root, case, args):
    fields = ("dataset n seed order budget_bytes repeat calibration_queries heldout_queries calibration_ways "
              "heldout_ways calibration_first_way calibration_last_way heldout_first_way heldout_last_way "
              "setup_name index_bytes eligible").split()
    repeats = int(options(args, "--repeats")[0])
    for engine, rows in read_pairs(root, case, "trace.csv", fields):
        groups = defaultdict(dict)
        for row in rows:
            rep, name = int(row["repeat"]), row["setup_name"]
            eligible = int(row["index_bytes"]) <= int(row["budget_bytes"])
            if (name in groups[rep] or row["dataset"] != options(args, "--source")[0].removeprefix("osm:")
                    or any(row[key] != options(args, flag)[0] for key, flag in (
                        ("seed", "--seed"), ("order", "--order"), ("budget_bytes", "--budget-bytes"),
                        ("calibration_queries", "--calibration-queries"), ("heldout_queries", "--queries")))
                    or row["eligible"] != ("1" if eligible else "0")):
                raise ValueError(f"{case}/{engine}: unexpected OSM input or candidate")
            if not eligible:
                if (row["selected"] != "0" or int(row["train_read_ns"]) != 0 or
                        any(row[k] for k in ("predicted_ns", "heldout_setup_ns", "heldout_read_ns",
                                             "heldout_total_ns", "policy_total_ns"))):
                    raise ValueError(f"{case}/{engine}: ineligible candidate was used")
            elif int(row["heldout_total_ns"]) != int(row["heldout_setup_ns"]) + int(row["heldout_read_ns"]):
                raise ValueError(f"{case}/{engine}: invalid OSM session total")
            groups[rep][name] = row
        if set(groups) != set(range(repeats)):
            raise ValueError(f"{case}/{engine}: incomplete OSM repeats")
        n = int(rows[0]["n"])
        entries = int(rows[0]["budget_bytes"]) // 8
        sparse = f"sparse_stride{(n + entries - 1) // entries}"
        totals = defaultdict(list)
        policy, calibration, deltas = [], [], []
        correct = 0
        for group in groups.values():
            selected = [r for r in group.values() if r["selected"] == "1"]
            if set(group) != {BINARY, PGM, sparse} or len(selected) != 1:
                raise ValueError(f"{case}/{engine}: missing or unexpected OSM control/selection")
            chosen = selected[0]
            fixed = {k: int(r["heldout_total_ns"]) for k, r in group.items() if r["eligible"] == "1"}
            for k, value in fixed.items():
                totals[k].append(value)
            fit, total = int(chosen["calibration_wall_ns"]), int(chosen["policy_total_ns"])
            if total != fit + fixed[chosen["setup_name"]]:
                raise ValueError(f"{case}/{engine}: policy total disagrees with calibration and held-out time")
            policy.append(total)
            calibration.append(fit)
            deltas.append(fixed[BINARY] - total)
            correct += fixed[chosen["setup_name"]] == min(fixed.values())
        if any(len({r["index_bytes"] for r in rows if r["setup_name"] == name}) != 1
               for name in (BINARY, PGM, sparse)):
            raise ValueError(f"{case}/{engine}: index allocation changed between repeats")
        yield dict(case=case, engine=engine, order=rows[0]["order"], queries=rows[0]["heldout_queries"],
                   repeats=repeats, calibration_queries=rows[0]["calibration_queries"],
                   pgm_bytes=groups[0][PGM]["index_bytes"], pgm_eligible=groups[0][PGM]["eligible"],
                   binary_ms=median_ms(totals[BINARY]), pgm_ms=median_ms(totals[PGM]) if totals[PGM] else "",
                   sparse_ms=median_ms(totals[sparse]) if totals[sparse] else "", calibration_ms=median_ms(calibration),
                   policy_ms=median_ms(policy), policy_wins_vs_binary=sum(d > 0 for d in deltas),
                   paired_policy_saving_ms=median_ms(deltas), correct_selections=correct)


def write_rows(path, rows):
    temp = path.with_suffix(".csv.tmp")
    with temp.open("w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    temp.replace(path)


def verify_workload_checksums(root):
    # The SQL adapters and candidates have already agreed within each case.
    # Match the same seed across cases that reuse all or part of a workload.
    def binary_checksums(case):
        with (root / case / "sqlite" / "cost_sessions.csv").open(newline="", encoding="utf-8") as stream:
            return {(r["seed"], r["point_queries"], r["range_queries"]): int(r["checksum"])
                    for r in csv.DictReader(stream) if r["phase"] == "heldout" and r["setup_name"] == BINARY}

    point, ranges = binary_checksums("facebook"), binary_checksums("range")
    mixed = binary_checksums("mixed")
    for (seed, p, r), value in mixed.items():
        expected = (point[seed, p, "0"] + ranges[seed, "0", r]) % (1 << 64)
        if value != expected:
            raise ValueError(f"mixed: component checksum mismatch for seed {seed}, {p} points, {r} ranges")
    for key, value in binary_checksums("reference/facebook").items():
        if value != mixed[key]:
            raise ValueError(f"reference/facebook: mixed checksum mismatch for {key}")
    if (root / "seek").is_dir():
        for dataset in ("facebook", "wikipedia"):
            unprofiled = binary_checksums(dataset)
            for key, value in binary_checksums(f"seek/{dataset}").items():
                if value != unprofiled[key]:
                    raise ValueError(f"seek/{dataset}: point checksum mismatch for {key}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results_root", type=Path)
    root = parser.parse_args().results_root
    cost, trace = [], []
    for case, _, args in workloads(None, (root / "seek").is_dir()):
        if args[0] == "cost":
            cost.extend(summarize_cost(root, case, args))
        else:
            trace.extend(summarize_trace(root, case, args))
    verify_workload_checksums(root)
    write_rows(root / "cost_summary.csv", cost)
    write_rows(root / "trace_summary.csv", trace)
    print(f"Verified both engines in every case ({len(cost)} cost summaries, {len(trace)} OSM summaries).")


if __name__ == "__main__":
    main()
