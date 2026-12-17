"""Validate the event-log trials and summarize path choices and measured SQL times."""
import argparse
import csv
from collections import defaultdict
from pathlib import Path
from statistics import median


VARIANTS = ("sqlite-stat1", "sqlite-stat4", "duckdb")
METHODS = ("force_time", "force_device", "native", "pgm", "histogram", "exact")
INPUT_FIELDS = ("seed", "regime", "lo", "hi", "device", "actual_time_rows", "device_rows",
                "matched_rows", "checksum")
REGIMES = ("quiet", "normal", "burst")
SNAPSHOT_FIELDS = ("n", "groups", "seed", "repeats", "hours", "windows_per_regime",
                   "snapshot_fingerprint", "pgm_bytes", "histogram_bytes")


def methods(variant):
    return METHODS if variant == "duckdb" else (*METHODS, "pgm_likelihood", "histogram_likelihood", "exact_likelihood")


def read_csv(path):
    with path.open(newline="", encoding="utf-8-sig") as file:
        return list(csv.DictReader(file))


def write_csv(path, rows):
    temp = path.with_suffix(".csv.tmp")
    with temp.open("w", newline="", encoding="utf-8") as file:
        writer = csv.DictWriter(file, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)
    temp.replace(path)


def total(row):
    return sum(int(row[k]) for k in ("estimate_ns", "prepare_ns", "execute_ns"))


def read_variant(root, variant):
    path = root / variant
    meta = {r["field"]: r["value"] for r in read_csv(path / "metadata.csv")}
    windows = defaultdict(lambda: defaultdict(dict))
    inputs = {}
    shared_order = []
    for row in read_csv(path / "trials.csv"):
        window, rep, method = row["window_id"], int(row["repeat"]), row["method"]
        signature = tuple(row[k] for k in INPUT_FIELDS)
        if (row["engine"] not in {variant, variant.split("-")[0]}
                or row["seed"] != meta["seed"] or row["regime"] not in REGIMES
                or signature != inputs.setdefault(window, signature)
                or method not in methods(variant) or method in windows[window][rep]):
            raise ValueError(f"{variant}/{window}/{rep}: inconsistent inputs or duplicate method")
        if not (int(row["lo"]) < int(row["hi"])
                and 0 <= int(row["matched_rows"]) <= min(int(row["actual_time_rows"]), int(row["device_rows"]))
                and max(int(row["actual_time_rows"]), int(row["device_rows"])) <= int(meta["n"])
                and all(int(row[key]) >= 0 for key in ("estimate_ns", "prepare_ns", "execute_ns"))):
            raise ValueError(f"{variant}/{window}/{rep}: invalid bounds, counts or timing")
        model = method.removesuffix("_likelihood")
        if model in ("pgm", "histogram", "exact"):
            estimate = int(row["estimated_time_rows"])
            choice = "time" if estimate <= int(row["device_rows"]) else "device"
            if not 0 <= estimate <= int(meta["n"]) or (model == method and row["chosen_path"] != choice):
                raise ValueError(f"{variant}/{window}: invalid estimate or policy decision")
        elif row["estimated_time_rows"] or int(row["estimate_ns"]) != 0:
            raise ValueError(f"{variant}/{window}: unexpected external estimate")
        if model == "exact" and row["estimated_time_rows"] != row["actual_time_rows"]:
            raise ValueError(f"{variant}/{window}: exact rank disagrees with independent count")
        if method.startswith("force_") and row["chosen_path"] != method.removeprefix("force_"):
            raise ValueError(f"{variant}/{window}: forced path disagrees with observation")
        windows[window][rep][method] = row
        if model == method:
            shared_order.append((window, rep, method, row["estimated_time_rows"]))
    repeats = set(range(int(meta["repeats"])))
    for regime in REGIMES:
        if sum(sig[1] == regime for sig in inputs.values()) != int(meta["windows_per_regime"]):
            raise ValueError(f"{variant}: unexpected number of {regime} windows")
    if int(meta["histogram_bytes"]) > int(meta["pgm_bytes"]):
        raise ValueError(f"{variant}: histogram exceeds the PGM budget")
    for window, trials in windows.items():
        if set(trials) != repeats or any(set(trial) != set(methods(variant)) for trial in trials.values()):
            raise ValueError(f"{variant}/{window}: missing repeats or methods")
        if variant != "duckdb":
            for trial in trials.values():
                for model in ("pgm", "histogram", "exact"):
                    if trial[model]["estimated_time_rows"] != trial[model + "_likelihood"]["estimated_time_rows"]:
                        raise ValueError(f"{variant}/{window}: inconsistent {model} estimate")
    return meta, windows, inputs, shared_order


def summarize_variant(variant, meta, windows):
    window_rows = []
    for window, trials in sorted(windows.items()):
        forced = {path: median(total(t["force_" + path]) for t in trials.values())
                  for path in ("time", "device")}
        best_ns = min(forced.values())
        fastest = [k for k, ns in forced.items() if ns == best_ns]
        for method in methods(variant):
            rows = [t[method] for t in trials.values()]
            paths = {r["chosen_path"] for r in rows}
            if len(paths) != 1 or len({r["estimated_time_rows"] for r in rows}) != 1:
                raise ValueError(f"{variant}/{window}/{method}: choice or estimate changed on identical inputs")
            chosen = paths.pop()
            # A native DuckDB scan and a controlled DuckDB scanner do not share a physical index.
            comparable = chosen in forced and not (variant == "duckdb" and method == "native")
            row = rows[0]
            estimate = row["estimated_time_rows"]
            window_rows.append(dict(variant=variant, window_id=window, regime=row["regime"], method=method,
                                    actual_time_rows=int(row["actual_time_rows"]), device_rows=int(row["device_rows"]),
                                    matched_rows=int(row["matched_rows"]), estimated_time_rows=estimate,
                                    abs_error=abs(int(estimate) - int(row["actual_time_rows"])) if estimate else "",
                                    chosen_path=chosen, fastest_forced_path="|".join(fastest),
                                    chose_fastest=int(chosen in fastest) if comparable else "",
                                    choice_penalty_ms=(forced[chosen] - best_ns) / 1e6 if comparable else "",
                                    total_ms=median(total(r) for r in rows) / 1e6,
                                    estimate_us=median(int(r["estimate_ns"]) for r in rows) / 1e3))

    summary = []
    for regime in (*REGIMES, "all"):
        for method in methods(variant):
            selected = [w for w in window_rows if w["method"] == method and regime in ("all", w["regime"])]
            if not selected:
                raise ValueError(f"{variant}: no {regime} windows")
            ids = [w["window_id"] for w in selected]
            repeats = range(int(meta["repeats"]))
            pass_ns = [sum(total(windows[i][r][method]) for i in ids) for r in repeats]
            native_ns = [sum(total(windows[i][r]["native"]) for i in ids) for r in repeats]
            scored = [w for w in selected if w["chose_fastest"] != ""]
            errors = [w["abs_error"] for w in selected if w["abs_error"] != ""]
            model = method.removesuffix("_likelihood")
            build_ns = int(meta[model + "_build_ns"]) if model in ("pgm", "histogram") else 0
            summary.append(dict(variant=variant, regime=regime, method=method, windows=len(selected),
                                repeats=int(meta["repeats"]), time_choices=sum(w["chosen_path"] == "time" for w in selected),
                                device_choices=sum(w["chosen_path"] == "device" for w in selected),
                                fastest_choices=sum(w["chose_fastest"] for w in scored), scored_windows=len(scored),
                                choice_penalty_ms=sum(w["choice_penalty_ms"] for w in scored) if scored else "",
                                mean_abs_range_error=sum(errors) / len(errors) if errors else "",
                                median_window_ms=median(w["total_ms"] for w in selected),
                                pass_ms=median(pass_ns) / 1e6, model_build_ms=build_ns / 1e6,
                                pass_plus_model_build_ms=(median(pass_ns) + build_ns) / 1e6,
                                paired_saving_vs_native_ms=median(n - p for n, p in zip(native_ns, pass_ns)) / 1e6,
                                pass_wins_vs_native=sum(p < n for n, p in zip(native_ns, pass_ns))))
    return window_rows, summary


def summarize(root):
    all_windows, all_summaries = [], []
    control = None
    for variant in VARIANTS:
        meta, windows, inputs, shared_order = read_variant(root, variant)
        protocol = (tuple(meta[key] for key in SNAPSHOT_FIELDS), meta.get("layout"), meta.get("physical_fingerprint"))
        observed = inputs, protocol, shared_order
        if control is not None and observed != control:
            raise ValueError(f"{variant}: snapshots, windows, checksums or order disagree across engines")
        control = observed
        detail, summary = summarize_variant(variant, meta, windows)
        all_windows.extend(detail)
        all_summaries.extend(summary)
    write_csv(root / "event_windows.csv", all_windows)
    write_csv(root / "event_summary.csv", all_summaries)
    return len(inputs)


def verify_layouts(chronological: Path, shuffled: Path):
    """Check that layout is the only changed input in the two experiment directories."""
    for variant in VARIANTS:
        original, _, old_inputs, old_order = read_variant(chronological, variant)
        permuted, _, new_inputs, new_order = read_variant(shuffled, variant)
        if original.get("layout", "chronological") != "chronological" or permuted.get("layout") != "shuffled":
            raise ValueError(f"{variant}: unexpected layout labels")
        if any(original[key] != permuted[key] for key in SNAPSHOT_FIELDS):
            raise ValueError(f"{variant}: snapshot, model sizes or workload configuration changed with layout")
        if old_inputs != new_inputs or old_order != new_order:
            raise ValueError(f"{variant}: query windows, answers, estimates or trial order changed with layout")
        if (original.get("physical_fingerprint") and permuted.get("physical_fingerprint")
                and original["physical_fingerprint"] == permuted["physical_fingerprint"]):
            raise ValueError(f"{variant}: identical physical order for different layouts")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results_root", type=Path)
    count = summarize(parser.parse_args().results_root)
    print(f"Verified {count} distinct windows in all {len(VARIANTS)} builds, including SQLite likelihood.")
