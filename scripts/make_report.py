#!/usr/bin/env python3
"""Aggregate benchmark CSVs, emit plots and a data-derived Markdown report."""

import argparse
import csv
import json
import os
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt


def read_csv(path):
    with path.open(newline="") as f:
        rows = [line for line in f if not line.startswith("#")]
    return list(csv.DictReader(rows))


def read_all(root, filename):
    result = []
    for path in sorted(root.glob(f"*/{filename}")):
        try:
            for row in read_csv(path):
                row["_result_dir"] = str(path.parent)
                result.append(row)
        except (OSError, csv.Error):
            continue
    return result


def fmt_num(value, digits=2):
    if value is None or value == "":
        return "n/a"
    return f"{float(value):,.{digits}f}"


def fmt_bytes(value):
    if value is None or value == "":
        return "n/a"
    return f"{int(value):,}"


def fmt_size(value):
    if value is None or value == "":
        return "not recorded"
    size = int(value)
    if size >= 1024 ** 3:
        return f"{size / (1024 ** 3):.2f} GiB ({size:,} B)"
    if size >= 1024 ** 2:
        return f"{size / (1024 ** 2):.2f} MiB ({size:,} B)"
    return f"{size:,} B"


def markdown_path(path, output_parent):
    return Path(os.path.relpath(path, start=output_parent)).as_posix()


def markdown_table(headers, rows):
    out = ["| " + " | ".join(headers) + " |",
           "| " + " | ".join("---" for _ in headers) + " |"]
    out.extend("| " + " | ".join(str(v) for v in row) + " |" for row in rows)
    return "\n".join(out)


def plot_epsilon(summary, plots):
    groups = {}
    for row in summary:
        if row["setup_name"].startswith("pgm_eps"):
            key = (row["_result_dir"], row["dataset"], row["n"])
            groups.setdefault(key, []).append(row)
    candidates = [
        (key, rows) for key, rows in groups.items()
        if len({row["epsilon"] for row in rows}) > 1
    ]
    candidates.sort(key=lambda item: (
        -len({row["epsilon"] for row in item[1]}),
        "dense" in item[0][1],
        item[0][1],
        -int(item[0][2]),
    ))
    rows = candidates[0][1] if candidates else []
    rows.sort(key=lambda r: int(r["epsilon"]))
    if not rows:
        return None, None, None, None
    eps = [int(r["epsilon"]) for r in rows]
    space = [int(r["index_bytes"]) for r in rows]
    fig, ax = plt.subplots(figsize=(7, 4.5))
    ax.plot(eps, space, marker="o")
    ax.set_xscale("log", base=2)
    ax.set_yscale("log")
    ax.set_xlabel("PGM epsilon")
    ax.set_ylabel("Index bytes (library-reported, log scale)")
    ax.set_title(
        f"PGM space vs epsilon — {rows[0]['dataset']}, n={int(rows[0]['n']):,}"
    )
    ax.grid(True, alpha=0.3)
    fig.tight_layout()
    path = plots / "pgm_space_vs_epsilon.png"
    fig.savefig(path, dpi=160)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(8.5, 4.5))
    for metric, label, marker in [
        ("point_p50_ns", "Point p50", "o"),
        ("point_p99_ns", "Point p99", "o"),
        ("range_p50_ns", "Range p50", "s"),
        ("range_p99_ns", "Range p99", "s"),
    ]:
        ax.plot(eps, [float(r[metric]) for r in rows], marker=marker, label=label)
    ax.set_xscale("log", base=2)
    ax.set_yscale("log")
    ax.set_xlabel("PGM epsilon")
    ax.set_ylabel("Latency (ns/query, log scale)")
    ax.set_title(f"PGM read latency vs epsilon — {rows[0]['dataset']}")
    ax.grid(True, alpha=0.3)
    ax.legend(loc="center left", bbox_to_anchor=(1.02, 0.5))
    fig.tight_layout(rect=(0, 0, 0.76, 1))
    latency_path = plots / "pgm_latency_vs_epsilon.png"
    fig.savefig(latency_path, dpi=160)
    plt.close(fig)
    return path, latency_path, rows[0]["dataset"], rows[0]["n"]


def plot_cache(summary, metadata, plots):
    rows = [r for r in summary if r["setup_name"] in ("btree", "pgm_eps64")
            and Path(r["_result_dir"]).name.startswith("cache_")]
    rows.sort(key=lambda r: int(r["n"]))
    if not rows:
        return None
    grouped = {}
    for row in rows:
        grouped.setdefault(int(row["n"]), {})[row["setup_name"]] = row
    sizes = sorted(grouped)
    machine = metadata.get("hardware", {})
    llc = int(machine.get("effective_llc_bytes", 0))
    bt_rows = [grouped[n]["btree"] for n in sizes if "btree" in grouped[n]]
    pg_rows = [grouped[n]["pgm_eps64"] for n in sizes if "pgm_eps64" in grouped[n]]
    bpk_btree = (int(bt_rows[-1]["index_bytes"]) / int(bt_rows[-1]["n"])) if bt_rows else 0
    bpk_pgm = (int(pg_rows[-1]["index_bytes"]) / int(pg_rows[-1]["n"])) if pg_rows else 0
    cross_btree = (llc / bpk_btree) if llc and bpk_btree else 0
    cross_pgm = (llc / bpk_pgm) if llc and bpk_pgm else 0

    fig, ax = plt.subplots(figsize=(8, 5))
    for setup, label, marker in [
        ("btree", "Setup 2: virtual table + STX B+tree", "o"),
        ("pgm_eps64", "Setup 3: virtual table + PGM ε=64", "s"),
    ]:
        valid = [(n, grouped[n][setup]) for n in sizes if setup in grouped[n]]
        if valid:
            ax.plot([n for n, _ in valid],
                    [float(r["point_p50_ns"]) for _, r in valid],
                    marker=marker, label=label)
    ax.set_xscale("log")
    ax.set_yscale("log")
    dataset_label = bt_rows[0]["dataset"] if bt_rows else pg_rows[0]["dataset"]
    ax.set_xlabel(f"Dataset keys ({dataset_label})")
    ax.set_ylabel("Point-query p50 (ns)")
    ax.set_title("Measured cache-size sweep")
    ax.grid(True, which="both", alpha=0.3)
    if llc:
        if cross_btree <= max(sizes):
            ax.axvline(cross_btree, color="tab:blue", linestyle="--",
                       label=f"B+tree index reaches LLC: {cross_btree:,.0f} keys")
        if cross_pgm <= max(sizes):
            ax.axvline(cross_pgm, color="tab:orange", linestyle=":",
                       label=f"PGM ε=64 index reaches LLC: {cross_pgm:,.0f} keys")
    ax.legend(fontsize=8)
    fig.tight_layout()
    path = plots / "cache_crossover.png"
    fig.savefig(path, dpi=160)
    plt.close(fig)
    def nearest_crossing(name, predicted):
        if not predicted or not sizes:
            return None, None
        before = [n for n in sizes if n <= predicted and name in grouped[n]]
        after = [n for n in sizes if n >= predicted and name in grouped[n]]
        return (before[-1] if before else None, after[0] if after else None)

    bt_pair = nearest_crossing("btree", cross_btree)
    pg_pair = nearest_crossing("pgm_eps64", cross_pgm)
    return {
        "path": path,
        "llc_bytes": llc,
        "btree_bytes_per_key": bpk_btree,
        "pgm_bytes_per_key": bpk_pgm,
        "btree_predicted_keys": cross_btree,
        "pgm_predicted_keys": cross_pgm,
        "btree_pair": bt_pair,
        "pgm_pair": pg_pair,
        "grouped": grouped,
        "sizes": sizes,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--results-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--plots-dir", type=Path, required=True)
    args = parser.parse_args()
    root = args.results_root
    plots = args.plots_dir
    plots.mkdir(parents=True, exist_ok=True)
    summary = read_all(root, "summary.csv")
    validations = read_all(root, "correctness.csv")
    validation_unique = {
        (v["setup"], v["dataset"], v["n"], v["point_queries"],
         v["range_queries"], v["status"], v["ground_truth"]): v
        for v in validations
    }
    validations = [validation_unique[key] for key in sorted(validation_unique)]
    amdahl = read_all(root, "amdahl.csv")
    perf = read_all(root, "perf_metrics.csv")
    run_notes = []
    root_note = root / "run_notes.md"
    if root_note.is_file():
        note = root_note.read_text().strip()
        if note:
            run_notes.append((root.name, note))
    for path in sorted(root.glob("*/run_notes.md")):
        note = path.read_text().strip()
        if note:
            run_notes.append((path.parent.name, note))
    metadata_rows = [
        json.loads(path.read_text())
        for path in sorted(root.glob("*/metadata.json"))
    ]
    hardware_signatures = {
        json.dumps(row.get("hardware", {}), sort_keys=True) for row in metadata_rows
    }
    dependency_signatures = {
        json.dumps(row.get("dependencies", {}), sort_keys=True) for row in metadata_rows
    }
    if len(hardware_signatures) > 1 or len(dependency_signatures) > 1:
        parser.error(
            "results root mixes machine or dependency metadata; use separate results roots "
            "so each report describes one comparable environment"
        )
    first_metadata = metadata_rows[0] if metadata_rows else None
    first_metadata = first_metadata or {}
    machine = first_metadata.get("hardware", {})
    dependencies = first_metadata.get("dependencies", {})
    perf_note = (machine.get("perf_notes") or "not recorded").rstrip(".")

    space_plot, latency_plot, epsilon_dataset, epsilon_n = plot_epsilon(summary, plots)
    cache_info = plot_cache(summary, first_metadata, plots)

    comparison = []
    dense = [r for r in summary if "dense" in r["dataset"]]
    comparison_dataset = dense[0]["dataset"] if dense else "no dense comparison available"
    if dense:
        by_setup = {r["setup_name"]: r for r in dense}
        floor = by_setup.get("floor")
        binary = by_setup.get("binary")
        btree = by_setup.get("btree")
        pgm = by_setup.get("pgm_eps64")
        native = by_setup.get("native_sqlite")
        for label, left, right in [
            ("Setup 1 − Setup 0: binary search cost, interface removed", binary, floor),
            ("Setup 3 ε=64 − Setup 0: PGM search cost, interface removed", pgm, floor),
            ("Setup 3 ε=64 vs Setup 1: PGM vs binary baseline", pgm, binary),
            ("Setup 2 vs Setup 4: B-tree-family comparison (implementation differs)", btree, native),
            ("Setup 3 ε=64 vs Setup 4: end-to-end PGM vs native SQLite", pgm, native),
        ]:
            if left and right:
                comparison.append((label,
                                   fmt_num(float(left["point_mean_ns"]) - float(right["point_mean_ns"])),
                                   fmt_num(float(left["range_mean_ns"]) - float(right["range_mean_ns"]))))

    space_candidates = [r for r in summary
                        if r["setup_name"] == "native_sqlite"
                        or r["setup_name"] == "btree"
                        or r["setup_name"].startswith("pgm_eps")]
    space_rows = []
    for row in space_candidates:
        rep = "SQLite dbstat pages" if row["setup_name"] == "native_sqlite" else "logical arrays + index"
        data_bytes = (int(row["native_table_page_bytes"]) if row["setup_name"] == "native_sqlite"
                      else int(row["total_bytes"]) - int(row["index_bytes"]))
        space_rows.append((row["dataset"], row["setup_name"], fmt_num(row["n"], 0), rep,
                           fmt_bytes(data_bytes), fmt_bytes(row["index_bytes"]),
                           fmt_bytes(row["total_bytes"]), fmt_num(row["index_percent"], 3)))
    applied_rows = [r for r in summary
                    if r["dataset"] == "osm_dc_route_clustered"
                    or "wiki_ts" in r["dataset"]
                    or r["dataset"] == "data/osm_dc_nodes.bin"]
    applied_table = [(r["dataset"], r["setup_name"], r["epsilon"],
                      fmt_num(r["n"], 0), fmt_num(r["point_p50_ns"], 0),
                      fmt_num(r["point_p99_ns"], 0), fmt_num(r["range_p50_ns"], 0),
                      fmt_num(r["range_p99_ns"], 0), fmt_bytes(r["index_bytes"]))
                     for r in applied_rows]
    matched_runs = {}
    for row in summary:
        if Path(row["_result_dir"]).name.startswith("cache_"):
            continue
        key = (row["dataset"], row["n"], row["_result_dir"])
        matched_runs.setdefault(key, {})[row["setup_name"]] = row
    complete_runs = [
        (key, setups) for key, setups in matched_runs.items()
        if {"btree", "pgm_eps64", "native_sqlite"}.issubset(setups)
    ]
    complete_runs.sort(key=lambda item: ("dense" in item[0][0], item[0][0], item[0][2]))
    subject = complete_runs[0][1] if complete_runs else {}
    subject_native = subject.get("native_sqlite")
    subject_pgm = subject.get("pgm_eps64")
    subject_btree = subject.get("btree")
    footprint_findings = []
    if subject_native and subject_pgm and subject_btree:
        btree_over_pgm = int(subject_btree["index_bytes"]) / max(int(subject_pgm["index_bytes"]), 1)
        sqlite_over_pgm = (
            int(subject_native["native_index_page_bytes"])
            / max(int(subject_pgm["index_bytes"]), 1)
        )
        footprint_findings = [
            f"On `{subject_pgm['dataset']}` (n={int(subject_pgm['n']):,}), Setup 3 at ε=64 stores "
            f"{int(subject_pgm['index_bytes']):,} index bytes versus Setup 2's "
            f"{int(subject_btree['index_bytes']):,} bytes ({btree_over_pgm:,.0f}x smaller). "
            "This compares the in-memory index structures, not total table footprints.",
            f"Native SQLite's secondary-index pages are "
            f"{int(subject_native['native_index_page_bytes']):,} B out of "
            f"{int(subject_native['total_bytes']):,} table+index page bytes "
            f"({float(subject_native['index_percent']):.2f}% of those pages, versus the earlier "
            "42.5% estimate). By these index-size metrics the PGM structure is "
            f"{sqlite_over_pgm:,.0f}x smaller than SQLite's index pages; the two storage "
            "accounting methods are not identical.",
        ]
    dense_pgm_binary = None
    if dense:
        dense_by_setup = {r["setup_name"]: r for r in dense}
        if "pgm_eps64" in dense_by_setup and "binary" in dense_by_setup:
            dense_pgm_binary = (
                float(dense_by_setup["pgm_eps64"]["point_mean_ns"])
                - float(dense_by_setup["binary"]["point_mean_ns"])
            )
    result_brief = list(footprint_findings)
    if subject_native and subject_pgm:
        result_brief.append(
            f"On the same sample, point-query p50 was "
            f"{int(float(subject_pgm['point_p50_ns'])):,} ns for Setup 3 and "
            f"{int(float(subject_native['point_p50_ns'])):,} ns for Setup 4 (native SQLite). "
            "This is a result for this dataset, machine, and run—not a general speed claim."
        )
    if dense_pgm_binary is not None:
        dense_n = int(dense_by_setup["pgm_eps64"]["n"])
        result_brief.append(
            f"On the {dense_n:,}-key dense dataset, Setup 3 ε=64 mean point latency was "
            f"{abs(dense_pgm_binary):,.2f} ns "
            f"{'slower' if dense_pgm_binary > 0 else 'faster'} than Setup 1 binary search."
        )
    if not result_brief:
        result_brief = [
            "No matched B-tree, PGM, and native SQLite comparison runs were found."
        ]

    validation_status = "PASS" if validations and all(v["status"] == "PASS" for v in validations) else "INCOMPLETE/FAIL"
    cache_rows = []
    if cache_info:
        for n in cache_info["sizes"]:
            group = cache_info["grouped"][n]
            b = group.get("btree")
            p = group.get("pgm_eps64")
            cache_rows.append((fmt_num(n, 0),
                               fmt_num(b["index_bytes"], 0) if b else "n/a",
                               fmt_num(b["point_p50_ns"], 0) if b else "n/a",
                               fmt_num(p["index_bytes"], 0) if p else "n/a",
                               fmt_num(p["point_p50_ns"], 0) if p else "n/a"))
    cache_details = ["No Setup 2/Setup 3 cache-size runs were collected."]
    if cache_info:
        bp = cache_info["btree_pair"]
        pp = cache_info["pgm_pair"]
        def p50_at(name, n):
            if n is None:
                return "outside measured size range"
            row = cache_info["grouped"][n].get(name)
            return f"n={n:,}, point p50={float(row['point_p50_ns']):,.0f} ns" if row else f"n={n:,}, missing"
        def p50_trend(name, pair):
            before, after = pair
            if before is None or after is None or before == after:
                return "no measured before/after pair"
            a = cache_info["grouped"][before][name]
            b = cache_info["grouped"][after][name]
            ratio = float(b["point_p50_ns"]) / max(float(a["point_p50_ns"]), 1.0)
            return f"nearest p50 ratio after/before={ratio:.2f}x"
        cache_parts = []
        if cache_info["llc_bytes"]:
            cache_parts.append(
                f"Theoretical crossings use the detected effective cache size "
                f"({fmt_bytes(cache_info['llc_bytes'])} B) and the largest measured "
                f"index-bytes-per-key: Setup 2 is {cache_info['btree_bytes_per_key']:.4f} B/key "
                f"(estimated crossing {cache_info['btree_predicted_keys']:,.0f} keys), "
                f"and Setup 3 ε=64 is {cache_info['pgm_bytes_per_key']:.6f} B/key "
                f"(estimated crossing {cache_info['pgm_predicted_keys']:,.0f} keys). "
                "These are linear size estimates, not observed cache events."
            )
        else:
            cache_parts.append(
                "No effective last-level/shared cache size was detected, so theoretical "
                "dataset-size crossings could not be calculated."
            )
        cache_parts.append(
            f"Setup 2 around its predicted threshold: {p50_at('btree', bp[0])} and "
            f"{p50_at('btree', bp[1])} ({p50_trend('btree', bp)}). "
            f"Setup 3 ε=64: {p50_at('pgm_eps64', pp[0])} and "
            f"{p50_at('pgm_eps64', pp[1])} ({p50_trend('pgm_eps64', pp)})."
        )
        first_n, last_n = cache_info["sizes"][0], cache_info["sizes"][-1]
        if first_n != last_n:
            for name, label in [("btree", "Setup 2"), ("pgm_eps64", "Setup 3 ε=64")]:
                first = cache_info["grouped"][first_n].get(name)
                last = cache_info["grouped"][last_n].get(name)
                if first and last:
                    ratio = float(last["point_p50_ns"]) / max(float(first["point_p50_ns"]), 1.0)
                    cache_parts.append(
                        f"Across the full measured range, {label} p50 changed from "
                        f"{float(first['point_p50_ns']):,.0f} ns at n={first_n:,} to "
                        f"{float(last['point_p50_ns']):,.0f} ns at n={last_n:,} "
                        f"({ratio:.2f}x)."
                    )
        if bp[0] is not None and bp[1] is not None and bp[0] != bp[1]:
            before = cache_info["grouped"][bp[0]]["btree"]
            after = cache_info["grouped"][bp[1]]["btree"]
            near_ratio = float(after["point_p50_ns"]) / max(float(before["point_p50_ns"]), 1.0)
            cache_parts.append(
                f"Across those nearest Setup 2 points, p50 changed by {near_ratio:.2f}x. "
                "Latency alone cannot establish that cache misses caused the change; "
                "interpret the trend with direct cache counters and repeated runs."
            )
        else:
            cache_parts.append(
                "The collected sizes do not provide two distinct Setup 2 measurements "
                "bracketing the predicted crossing, so no before/after latency change can be assessed."
            )
        cache_details = cache_parts
    cache_plot_markdown = (
        f"![Cache crossover sweep]({markdown_path(cache_info['path'], args.output.parent)})"
        if cache_info else "not available; run the cache-size sweep."
    )
    space_plot_markdown = (
        f"![PGM index size by epsilon]({markdown_path(space_plot, args.output.parent)})"
        if space_plot else "not available (no dense epsilon sweep found)"
    )
    latency_plot_markdown = (
        f"![PGM latency percentiles by epsilon]({markdown_path(latency_plot, args.output.parent)})"
        if latency_plot else "not available"
    )
    epsilon_sweep_description = (
        f"The plotted epsilon sweep uses `{epsilon_dataset}` with n={int(epsilon_n):,}."
        if epsilon_dataset else "No dataset with multiple PGM epsilon values was found."
    )
    run_notes_section = []
    if run_notes:
        run_notes_section = [
            "## Run-specific observations",
            "",
            *[f"- **{run_name}:** {' '.join(note.split())}"
              for run_name, note in run_notes],
            "",
        ]
    available_perf = [p for p in perf if not p["status"].startswith("unavailable")]
    if perf and not available_perf:
        perf_rows = [("all measured datasets", "Setups 2 and 3", "point and range",
                      "n/a", "n/a", "n/a",
                      "; ".join(sorted({p["status"] for p in perf})))]
    else:
        perf_rows = [(p["dataset"], p["setup_name"], p["query_type"],
                      p["llc_loads"] or "n/a", p["llc_load_misses"] or "n/a",
                      p["misses_per_load"] or "n/a", p["status"])
                     for p in (available_perf or perf)]
    lines = [
        "# PGM-index in SQLite: space and read-latency results",
        "",
        "> This report addresses whether a PGM index reduces the memory consumed by a secondary index once used behind SQLite's read-only virtual-table interface, and what read-latency cost or benefit accompanies that change. It does not assume that PGM wins.",
        "",
        "## Machine and software",
        "",
        f"- CPU: {machine.get('cpu_brand', 'not recorded')}; {machine.get('physical_cores', 'n/a')} physical / {machine.get('logical_cores', 'n/a')} logical cores.",
        f"- L3 cache detected: {fmt_size(machine.get('l3_cache_bytes'))}. Effective cache threshold: {fmt_size(machine.get('effective_llc_bytes'))}; source: {machine.get('llc_description', 'not recorded')}.",
        f"- RAM: {fmt_size(machine.get('ram_bytes'))}; OS: {machine.get('os_name', 'n/a')} {machine.get('os_release', '')} {machine.get('arch', '')}.",
        f"- SQLite: {machine.get('sqlite_version', 'not recorded')}.",
        f"- PGM-index revision: `{dependencies.get('pgm_index_revision', 'not recorded')}`; SOSD revision: `{dependencies.get('sosd_revision', 'not recorded')}`.",
        f"- Correctness status in collected runs: **{validation_status}**.",
        "",
        f"This report describes the host recorded above. Hardware-counter status: {perf_note}.",
        "",
        "## Result in brief",
        "",
        *[f"- {finding}" for finding in result_brief],
        "",
        "## Correctness validation",
        "",
        "Before timing, each setup is checked against an independent linear-scan reference on the validation subset recorded in the table (or the full dataset when smaller). A mismatch aborts the run. The read-only check also attempts an `UPDATE` against each virtual table and records SQLite's rejection and unchanged `total_changes`; native-table fixture construction happens before timing.",
        "",
        markdown_table(["Setup", "Dataset", "n", "Point checks", "Range checks", "Status"],
                       [(v["setup"], v["dataset"], fmt_num(v["n"], 0),
                         fmt_num(v["point_queries"], 0),
                         fmt_num(v["range_queries"], 0), v["status"])
                        for v in validations]),
        "",
        "## Setup decomposition (mean ns/query)",
        "",
        f"All decomposition values below use `{comparison_dataset}` on the machine above.",
        "Each delta is left setup minus right setup; a negative value means the left setup measured faster.",
        "",
        markdown_table(["Comparison", "Point Δ ns", "Range Δ ns"], comparison),
        "",
        "The Setup 2 structure is STX's in-memory B+tree, while Setup 4 is SQLite's own B-tree. They are the same B-tree family but not identical implementations, so this is an interface-plus-implementation comparison, **not** a mathematically pure interface-only delta. Setup 3 vs Setup 4 is the end-to-end result and must be read together with Setup 3 vs Setup 0 and Setup 1 vs Setup 0.",
        "",
        "These are single-run sample means; setup timings were collected sequentially, not in randomized repeated trials. Small or negative deltas (including Setup 3 ε=64 − Setup 0 for dense range scans, if present) can reflect run-to-run noise and are not evidence that adding a search makes the operation intrinsically faster. The per-query distributions are retained for reanalysis.",
        "",
        "## Index and total footprint",
        "",
        markdown_table(["Dataset", "Setup", "n", "Footprint basis", "Data/table (B)",
                        "Index (B)", "Total (B)", "Index / total (%)"],
                       space_rows),
        "",
        "Native SQLite page sizes come from `dbstat`. For virtual-table setups, the data estimate is the logical in-memory key/value arrays and the index is the strategy's reported in-memory index size. These are different representations, so compare the index columns and percentages with care; they are not byte-for-byte equivalent total-footprint measurements. `Index / total` is the index divided by data-plus-index bytes.",
        "",
        "## PGM epsilon sweep",
        "",
        f"- Space plot: {space_plot_markdown}",
        f"- Latency plot: {latency_plot_markdown}.",
        "",
        epsilon_sweep_description,
        "The epsilon axis and plotted metric axis are logarithmic so the space/time changes remain visible across orders of magnitude. Each point's p50/p95/p99 and per-query latency are preserved in the raw `query_latencies.csv` files. Current builds report the retained capacity of PGM segment and level-offset buffers. Historical runs using `PGMIndex::size_in_bytes()` counted occupied elements. Segment counts and bytes per segment are also written to the summary.",
        "",
        "## Cache-crossover analysis",
        "",
        f"- Plot: {cache_plot_markdown}",
        "",
        "**Predicted versus observed:**",
        "",
        *[f"- {finding}" for finding in cache_details],
        "",
        markdown_table(["n keys", "Setup 2 index (B)", "Setup 2 point p50 (ns)",
                        "Setup 3 ε=64 index (B)", "Setup 3 point p50 (ns)"], cache_rows),
        "",
        "- The vertical lines, when present, estimate where each index's measured bytes/key would equal the detected effective cache size. They assume the measured bytes/key remains constant as the dataset grows.",
        "- A latency change near an estimated threshold is not proof of a cache-miss effect. Use repeated runs and available hardware counters to test that mechanism.",
        "",
        "### Direct cache counters",
        "",
        markdown_table(["Dataset", "Setup", "Workload", "LLC loads", "LLC load misses",
                        "Misses / load", "Status"], perf_rows),
        "",
        "## Amdahl ceiling",
        "",
        markdown_table(["Dataset", "n", "Native mean ns", "SELECT ? mean ns", "x proxy",
                        "Ceiling proxy", "PGM ε=64 mean ns", "Native/PGM"],
                       [(a["dataset"], fmt_num(a["n"], 0),
                         fmt_num(a["native_point_mean_ns"]),
                         fmt_num(a["select_parameter_mean_ns"]),
                         fmt_num(a["index_fraction_proxy"], 4),
                         fmt_num(a["speedup_ceiling_proxy"]),
                         fmt_num(a["pgm_eps64_point_mean_ns"]),
                         fmt_num(a["measured_native_over_pgm_speedup"]))
                        for a in amdahl]),
        "",
        "The current Amdahl `x` is a baseline-subtraction proxy: `x = (native indexed query mean − SELECT ? mean) / native indexed query mean`. SQLite does not expose portable per-statement time split into index lookup versus VDBE/planning, so this is not a direct internal phase timer. Any measured speedup above this proxy ceiling must be investigated rather than accepted.",
        "",
        "## Applied workloads and limitations",
        "",
        markdown_table(["Applied dataset/workload", "Setup", "ε", "n keys",
                        "Point p50 (ns)", "Point p99 (ns)", "Range p50 (ns)",
                        "Range p99 (ns)", "Index (B)"], applied_table),
        "",
        "- Offline navigation: Washington, D.C. Geofabrik node coordinates, with clustered point lookups taken from actual OSM way node-reference sequences and contiguous node-ID range blocks. All 100,000 route lookups were checked against source coordinates; all 10,000 range-result cardinalities were checked against the sorted source keys. Raw route and range CSVs include hits/rows and per-query times.",
        "- The second applied workload uses SOSD Wikipedia timestamps for read-only timestamp lookups and ranges. Payloads are generated row ordinals because the SOSD key file contains keys only. The project brief did not specify another applied domain, so this is a documented time-series proxy rather than a reconstruction of an unstated workload.",
        "- No writes are supported by the virtual table (`xUpdate == nullptr`); no WAL, persistence, crash recovery, dynamic index, or write path is implemented. Native SQLite fixture population/index creation is setup work and excluded from timed read-only queries.",
        f"- Hardware-counter note: {perf_note}. Direct LLC miss confirmation is available only when supported and permitted by the host.",
        "- Full per-query latency files in each run's `raw/` directory are intentionally Git-ignored because they can be large; see `README.md` for their location and handoff guidance. The compact per-run summaries and machine metadata remain in the result directories.",
        "- Timings describe the recorded host and should not be generalized across machines. SOSD files may be rank-sampled to fit available memory; each result records the actual key count.",
        "- Setup 2 uses STX B+tree rather than SQLite's private internal B-tree implementation; treat Setup 2 vs 4 as a practical B-tree-family comparison, not pure interface overhead.",
        "",
        *run_notes_section,
        "## Reproduction",
        "",
        "See `README.md` for clean-checkout setup, dependency and data downloads, experiment commands, and raw per-query CSV details.",
        "",
    ]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text("\n".join(lines))
    print(f"Wrote {args.output}")
    for plot in (space_plot, latency_plot, cache_info["path"] if cache_info else None):
        if plot:
            print(f"Wrote {plot}")


if __name__ == "__main__":
    main()
