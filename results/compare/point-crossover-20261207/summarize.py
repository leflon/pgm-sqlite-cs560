"""Validate both engines' point-crossover runs, then write paired totals to summary.csv."""
import csv
from itertools import product
from pathlib import Path
from statistics import median

ROOT = Path(__file__).resolve().parent
DATASETS = {"facebook": "fb_200M_uint64", "wikipedia": "wiki_ts_200M_uint64"}
SHARED = ("binary", "pgm_eps64", "sparse_stride123")
CANDIDATES = {"duckdb": SHARED, "sqlite": (*SHARED, "pgm_eps16", "pgm_eps256", "pgm_eps1024")}
POINT_COUNTS = (1_000, 100_000, 400_000)
SESSIONS = [("calibration", 20_000, 256), *(("heldout", n, 0) for n in POINT_COUNTS)]
REPEATS = range(7)
BUDGET_BYTES = 65_536


def read_run(dataset, engine):
    path = ROOT / dataset / engine / "cost_sessions.csv"
    with path.open(encoding="utf-8-sig", newline="") as source:
        rows = list(csv.DictReader(source))
    expected = set(product(SESSIONS, REPEATS, CANDIDATES[engine]))
    if len(rows) != len(expected):
        raise ValueError(f"{path}: expected {len(expected)} rows, found {len(rows)}")
    totals, checksums, sizes = {}, {}, {}
    for row in rows:
        repeat, seed = int(row["repeat"]), int(row["seed"])
        phase, points, ranges = row["phase"], int(row["point_queries"]), int(row["range_queries"])
        name = row["setup_name"]
        key = ((phase, points, ranges), repeat, name)
        if key not in expected:
            raise ValueError(f"{path}: duplicate or unexpected result {key}")
        expected.remove(key)
        if Path(row["dataset"]).name != DATASETS[dataset] or int(row["n"]) != 1_000_000:
            raise ValueError(f"{path}: unexpected input dataset in {key}")
        if seed != 560 + 4 * repeat + (2 if phase == "heldout" else 0):
            raise ValueError(f"{path}: unexpected seed {seed} in {key}")
        checksum = int(row["checksum"])
        if checksums.setdefault(key[:2], checksum) != checksum:
            raise ValueError(f"{path}: strategies returned different checksums in {key[:2]}")
        size = int(row["index_bytes"])
        if sizes.setdefault(name, size) != size or not 0 <= size <= BUDGET_BYTES:
            raise ValueError(f"{path}: inconsistent or over-budget index size {size} for {name}")
        total = int(row["total_ns"])
        if not 0 <= int(row["build_time_ns"]) <= int(row["setup_ns"]) <= total or total <= 0:
            raise ValueError(f"{path}: invalid timing in {key}")
        if phase == "heldout":
            totals[points, repeat, name] = total
    print(f"Verified {len(rows)} rows in {path.relative_to(ROOT)}")
    return totals, checksums, {name: sizes[name] for name in SHARED}


def summarize(dataset, engine, points, totals, sizes):
    binary, pgm, sparse = ([totals[points, r, name] for r in REPEATS] for name in SHARED)
    deltas = [b - p for b, p in zip(binary, pgm)]
    # Positive paired deltas indicate a faster PGM session. Each percentage uses its own binary time.
    return {
        "dataset": dataset, "engine": engine, "point_queries": points, "repeats": len(REPEATS),
        "binary_index_bytes": sizes["binary"], "pgm_eps64_index_bytes": sizes["pgm_eps64"],
        "sparse_stride123_index_bytes": sizes["sparse_stride123"],
        "binary_median_total_ms": median(binary) / 1e6,
        "pgm_eps64_median_total_ms": median(pgm) / 1e6,
        "sparse_stride123_median_total_ms": median(sparse) / 1e6,
        "paired_binary_minus_pgm_median_ms": median(deltas) / 1e6,
        "paired_binary_minus_pgm_median_pct_of_binary": median(100 * d / b for d, b in zip(deltas, binary)),
        "paired_binary_minus_pgm_min_ms": min(deltas) / 1e6,
        "paired_binary_minus_pgm_max_ms": max(deltas) / 1e6,
        "pgm_wins_vs_binary": sum(d > 0 for d in deltas),
        "pgm_losses_vs_binary": sum(d < 0 for d in deltas),
        "pgm_ties_vs_binary": deltas.count(0),
    }


def main():
    output = []
    for dataset in DATASETS:
        reference = None
        for engine in CANDIDATES:
            totals, checksums, sizes = read_run(dataset, engine)
            if reference is not None and (checksums, sizes) != reference:
                raise ValueError(f"{dataset}: engines disagree on a checksum or shared index size")
            reference = checksums, sizes
            output.extend(summarize(dataset, engine, n, totals, sizes) for n in POINT_COUNTS)
    dest = ROOT / "summary.csv"
    temp = dest.with_suffix(".csv.tmp")
    with temp.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=output[0])
        writer.writeheader()
        writer.writerows(output)
    temp.replace(dest)
    print(f"Wrote {len(output)} summary rows to {dest}")


if __name__ == "__main__":
    main()
