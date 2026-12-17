"""Verify live index-selection runs and compare paid selection with a single fixed strategy."""
import argparse
import csv
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import mean, median
from tempfile import NamedTemporaryFile


SQLITE_DUCKDB = ("sqlite", "duckdb")
ENGINES = (*SQLITE_DUCKDB, "postgres")
CANDIDATES = ("binary", "pgm64", "sparse123")
ARMS = {*CANDIDATES, "selector"}
BUDGET = 65_536


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def rows_by_key(path, key_fields):
    rows = {}
    for row in read_csv(path):
        key = tuple(row[name] for name in key_fields)
        if key in rows:
            raise ValueError(f"{path}: repeated row {key}")
        rows[key] = row
    if not rows:
        raise ValueError(f"{path}: empty file")
    return rows


def check(condition, directory, message):
    if not condition:
        raise ValueError(f"{directory}: {message}")


def read_case(directory, protocol=None, source=None):
    calibration = rows_by_key(directory / "calibration.csv", ("repeat", "candidate"))
    trials = rows_by_key(directory / "trials.csv", ("repeat", "queries", "arm"))
    first = next(iter(trials.values()))
    base_seed, n = int(first["seed"]), int(first["n"])
    repeats = {int(r["repeat"]) for r in trials.values()}
    horizons = {int(r["queries"]) for r in trials.values()}
    check(repeats == set(range(len(repeats))) and n > 0 and min(horizons) > 0,
          directory, "invalid repetitions, size or horizon")
    check(len(calibration) == len(repeats) * len(CANDIDATES), directory, "missing calibration")
    check(len(trials) == len(repeats) * len(horizons) * len(ARMS), directory, "missing trials")
    result = defaultdict(dict)
    shared_inputs = []
    model_bytes = {}
    calibration_count = int(next(iter(calibration.values()))["cal_queries"])
    check(calibration_count > 0, directory, "no calibration queries")
    if protocol:
        expected_horizons = set(map(int, protocol["--horizons"].split(",")))
        check(horizons == expected_horizons and len(repeats) == int(protocol["--repeats"])
              and base_seed == int(protocol["--seed"]) and calibration_count == int(protocol["--calibration-queries"])
              and 0 < n <= int(protocol["--rows"]) and first["dataset"] == source,
              directory, "raw observations differ from run.json")
    for rep in sorted(repeats):
        cal = {s: calibration[str(rep), s] for s in CANDIDATES}
        wall = int(cal["binary"]["calibration_ns"])
        check(wall >= sum(int(r["setup_ns"]) + int(r["read_ns"]) for r in cal.values())
              and {int(r["cal_order"]) for r in cal.values()} == set(range(len(cal))),
              directory, "invalid calibration timing or order")
        for s, r in cal.items():
            size = int(r["index_bytes"])
            check(r["dataset"] == first["dataset"] and int(r["n"]) == n and int(r["seed"]) == base_seed
                  and int(r["cal_seed"]) == base_seed + 2 * rep and int(r["cal_queries"]) == calibration_count
                  and r["checksum"] == cal["binary"]["checksum"] and int(r["calibration_ns"]) == wall
                  and size >= 0 and size == model_bytes.setdefault(s, size)
                  and min(int(r[k]) for k in ("setup_ns", "read_ns")) >= 0,
                  directory, f"inconsistent training rows, repeat {rep}, candidate {s}")
            shared_inputs.append(("cal", rep, s, r["dataset"], n, base_seed, r["cal_seed"],
                                  calibration_count, r["cal_order"], r["checksum"], size))
        eligible = [s for s in CANDIDATES if model_bytes[s] <= BUDGET]
        sessions = {}
        for h in sorted(horizons):
            group = {a: trials[str(rep), str(h), a] for a in ARMS}
            selected = min(eligible, key=lambda s: int(cal[s]["setup_ns"]) * calibration_count
                           + int(cal[s]["read_ns"]) * h)
            checksum = group["binary"]["checksum"]
            check(len({r["run_order"] for r in group.values()}) == len(group),
                  directory, f"duplicate arm slots at repeat {rep}, horizon {h}")
            for a in (*CANDIDATES, "selector"):
                r = group[a]
                auto = a == "selector"
                chosen = selected if auto else a
                setup, read, training, decision, total = (int(r[k]) for k in
                    ("setup_ns", "read_ns", "calibration_ns", "selection_ns", "total_ns"))
                check(r["chosen"] == chosen and r["checksum"] == checksum and r["dataset"] == first["dataset"]
                      and int(r["index_bytes"]) == model_bytes[chosen] and int(r["n"]) == n
                      and int(r["seed"]) == base_seed and int(r["eval_seed"]) == base_seed + 2 * rep + 1,
                      directory, f"workload, index or calibration-only selection mismatch: {rep}/{h}/{a}")
                check(min(setup, read, training, decision) >= 0 and training == (wall if auto else 0)
                      and (auto or decision == 0) and total == setup + read + training + decision,
                      directory, f"timing mismatch: {rep}/{h}/{a}")
                # The same independent live session services all applicable prefixes of an arm.
                key = a, chosen
                if key in sessions:
                    old_setup, old_read, slot = sessions[key]
                    check(setup == old_setup and read >= old_read and r["run_order"] == slot,
                          directory, f"live session did not persist: {rep}/{h}/{a}")
                sessions[key] = setup, read, r["run_order"]
            fixed_slots = tuple(group[s]["run_order"] for s in CANDIDATES)
            shared_inputs.append(("eval", rep, h, group["binary"]["eval_seed"], checksum, fixed_slots))
            result[h][rep] = group
    return dict(result), {s for s in CANDIDATES if model_bytes[s] <= BUDGET}, shared_inputs


def summarize_group(engine, scope, dataset, horizon, cells, eligible):
    # Each cell is one fresh deployment at the given workload and planned lifetime.
    # Average across repetitions only after summing the identical workload mix per repetition.
    reps = sorted(cells[0])
    check(all(set(cell) == set(reps) for cell in cells), engine, "unpaired repeats")
    def totals(arm, field="total_ns"):
        return [sum(int(cell[i][arm][field]) for cell in cells) for i in reps]

    fixed = {s: mean(totals(s)) for s in CANDIDATES}
    best = min((s for s in CANDIDATES if s in eligible), key=fixed.get)
    policy = totals("selector")
    optimal_by_case = []
    for cell in cells:
        first = next(iter(cell.values()))
        candidates = [s for s in CANDIDATES if int(first[s]["index_bytes"]) <= BUDGET]
        optimal_by_case.append(min(candidates, key=lambda s: sum(int(g[s]["total_ns"]) for g in cell.values())))
    # This oracle sees each case's average timings after execution; it pays no search cost.
    oracle = sum(mean(int(g[s]["total_ns"]) for g in cell.values()) for cell, s in zip(cells, optimal_by_case))
    counts = Counter(g["selector"]["chosen"] for cell in cells for g in cell.values())
    gaps = [b - p for b, p in zip(totals(best), policy)]
    # Sensitivity check: use the chosen strategy's separately recorded fixed run
    # for this same repeat and charge the selection costs. Headline uses the
    # selector's own measured deployment and reads.
    replay = [sum(int(cell[i][cell[i]["selector"]["chosen"]]["total_ns"])
                  + int(cell[i]["selector"]["calibration_ns"])
                  + int(cell[i]["selector"]["selection_ns"]) for cell in cells) for i in reps]
    ms = 1_000_000
    return dict(engine=engine, scope=scope, dataset=dataset, queries=horizon, deployments=len(cells),
                repeats=len(reps), best_fixed=best,
                **{s + "_ms": v / ms for s, v in fixed.items()},
                fixed_ms=fixed[best] / ms, selector_ms=mean(policy) / ms,
                saving_ms=mean(gaps) / ms, saving_pct=100 * mean(gaps) / fixed[best],
                oracle_ms=oracle / ms, oracle_headroom_ms=(fixed[best] - oracle) / ms,
                replayed_selector_ms=mean(replay) / ms,
                replayed_saving_pct=100 * (fixed[best] - mean(replay)) / fixed[best],
                calibration_ms=mean(totals("selector", "calibration_ns")) / ms,
                selection_ms=mean(totals("selector", "selection_ns")) / ms,
                setup_ms=mean(totals("selector", "setup_ns")) / ms,
                read_ms=mean(totals("selector", "read_ns")) / ms,
                paired_wins=sum(g > 0 for g in gaps), paired_median_saving_ms=median(gaps) / ms,
                paired_min_saving_ms=min(gaps) / ms, paired_max_saving_ms=max(gaps) / ms,
                **{"chose_" + s: counts[s] for s in CANDIDATES},
                oracle_matches=sum(g["selector"]["chosen"] == s
                                   for cell, s in zip(cells, optimal_by_case) for g in cell.values()))


@dataclass
class Run:
    root: Path
    manifest: dict
    options: dict
    cells: dict
    eligible: dict
    inputs: dict


def load_run(root):
    files = list(root.glob("*/*/trials.csv"))
    datasets = sorted({p.parent.parent.name for p in files})
    engines = {p.parent.name for p in files}
    check(engines and engines <= set(ENGINES), root, "missing or unknown engine in trials")
    manifest, options = {}, {}
    if (root / "run.json").is_file():
        manifest = json.loads((root / "run.json").read_text(encoding="utf-8"))
        check(set(datasets) == set(manifest["datasets"]) and engines == set(manifest["sha256"]),
              root, "datasets or engines differ from run.json")
        args = manifest["options"]
        options = dict(zip(args[::2], args[1::2]))
        check(2 * len(options) == len(args), root, "malformed or duplicate manifest options")
    cells, budgets, protocols = {}, {}, {}
    for e in ENGINES:
        if e not in engines:
            continue
        cells[e] = {}
        for dataset in datasets:
            source = manifest.get("datasets", {}).get(dataset)
            measured, eligible, inputs = read_case(root / dataset / e, options, source)
            check(protocols.setdefault(dataset, inputs) == inputs, root,
                  f"{dataset}: engines disagree on inputs, index sizes, or fixed order")
            cells[e][dataset] = measured
            budgets[e, dataset] = eligible
    return Run(root, manifest, options, cells, budgets, protocols)


def summary_rows(run):
    rows = []
    for e, cases in run.cells.items():
        datasets = sorted(cases)
        horizons = sorted(cases[datasets[0]])
        check(all(set(horizons) == set(cases[d]) for d in datasets), e, "unequal lifetime schedules")
        for d in datasets:
            for h in horizons:
                rows.append(summarize_group(e, "case", d, h, [cases[d][h]], run.eligible[e, d]))
        common = set.intersection(*(run.eligible[e, d] for d in datasets))
        for h in horizons:
            rows.append(summarize_group(e, "horizon", "all", h, [cases[d][h] for d in datasets], common))
        rows.append(summarize_group(e, "portfolio", "all", "all",
                    [cases[d][h] for d in datasets for h in horizons], common))
    return rows


def write_summary(target, rows):
    with NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=target.parent, delete=False) as file:
        temp = Path(file.name)
        writer = csv.DictWriter(file, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    temp.replace(target)


def summarize(root):
    rows = summary_rows(load_run(root))
    write_summary(root / "reuse_summary.csv", rows)
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results_root", type=Path)
    summary = summarize(parser.parse_args().results_root)
    print(f"Verified live sessions and wrote {len(summary)} comparisons.")
