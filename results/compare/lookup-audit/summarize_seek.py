r"""From the repo root: results\compare\lookup-audit\build_probe.cmd, then
build\lookup-audit\seek_probe.exe results/compare/lookup-audit/seek_raw.csv
and python results/compare/lookup-audit/summarize_seek.py.
"""
from collections import defaultdict
from csv import DictReader, DictWriter
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent


def read(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(DictReader(stream))


def summarize():
    raw = read(HERE / "seek_raw.csv")
    assert len(raw) == 112
    summary = []
    per_seed = []
    for data in ("facebook", "wikipedia"):
        sql = read(HERE.parent / "point-crossover-20261207" / data / "duckdb" / "cost_sessions.csv")
        for n in (100_000, 400_000):
            current = [r for r in raw if r["dataset"] == data and int(r["point_queries"]) == n]
            by_seed = defaultdict(list)
            for r in current:
                by_seed[int(r["seed"])].append(r)
            assert sorted(by_seed) == list(range(562, 587, 4))
            paired = []
            for seed, rows in by_seed.items():
                sql_rows = [r for r in sql if r["phase"] == "heldout" and int(r["seed"]) == seed and int(r["point_queries"]) == n]
                assert len(sql_rows) == 3 and len({r["checksum"] for r in sql_rows} | {r["sql_checksum"] for r in rows}) == 1
                assert len({r["rank_checksum"] for r in rows}) == 1
                timings = {}
                for label in ("binary", "pgm_eps64"):
                    pair = [r for r in rows if r["index"] == label]
                    assert sorted(int(r["slot"]) for r in pair) == [0, 1]
                    assert sorted(int(r["block"]) for r in pair) == [0, 1]
                    timings[label] = median(int(r["seek_total_ns"]) / n for r in pair)
                delta = timings["binary"] - timings["pgm_eps64"]
                paired.append((timings["binary"], timings["pgm_eps64"], delta))
                per_seed.append(dict(dataset=data, point_queries=n, seed=seed, binary_ns=timings["binary"],
                                     pgm_ns=timings["pgm_eps64"], binary_minus_pgm_ns=delta))
            binary, pgm, deltas = map(list, zip(*paired))
            summary.append(dict(dataset=data, point_queries=n, seeds=len(paired), binary_ns=median(binary),
                                pgm_ns=median(pgm), paired_saving_ns=median(deltas),
                                min_saving_ns=min(deltas), max_saving_ns=max(deltas),
                                pgm_wins=sum(d > 0 for d in deltas)))
    for path, rows in [(HERE / "seek_summary.csv", summary), (HERE / "seek_paired.csv", per_seed)]:
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = DictWriter(stream, rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
    print("Verified 112 measurements, all 28 SQL checksums, and balanced slot and block orders.")
    for row in summary:
        print(row)


if __name__ == "__main__":
    summarize()
