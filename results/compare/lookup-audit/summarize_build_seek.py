"""Summarize the new index build plus lookup benchmark.

From the repository root run:
  results/compare/lookup-audit/build_probe.cmd build-seek
  build/lookup-audit/build_seek_probe.exe results/compare/lookup-audit/build_seek_raw.csv
  python results/compare/lookup-audit/summarize_build_seek.py
"""
from csv import DictReader, DictWriter
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent


def main():
    with (HERE / "build_seek_raw.csv").open(newline="", encoding="utf-8") as src:
        raw = list(DictReader(src))
    with (HERE / "seek_raw.csv").open(newline="", encoding="utf-8") as src:
        ranks = {(r["dataset"], r["seed"]): r["rank_checksum"] for r in DictReader(src)
                 if r["point_queries"] == "400000"}
    assert len(raw) == 168
    result = []
    for data in ("facebook", "wikipedia"):
        for count in (400_000, 1_000_000, 2_000_000):
            times = {name: [] for name in ("binary", "pgm_eps64")}
            build = []
            for seed in range(562, 587, 4):
                rows = [r for r in raw if int(r["point_queries"]) == count and int(r["seed"]) == seed
                        and r["dataset"] == data]
                assert len(rows) == 4 and len({r["rank_checksum"] for r in rows}) == 1
                if count == 400_000:
                    assert rows[0]["rank_checksum"] == ranks[data, str(seed)]
                for r in rows:
                    assert int(r["total_ns"]) == int(r["setup_ns"]) + int(r["seek_ns"])
                for label in times:
                    pair = [r for r in rows if r["index"] == label]
                    for name in ("slot", "block"):
                        assert sorted(int(r[name]) for r in pair) == [0, 1]
                    times[label].append(median(int(r["total_ns"]) / 1e6 for r in pair))
                    if label == "pgm_eps64":
                        build.append(median(int(r["setup_ns"]) / 1e6 for r in pair))
            deltas = [b - p for b, p in zip(times["binary"], times["pgm_eps64"])]
            result.append(dict(dataset=data, point_queries=count, seeds=len(deltas),
                               binary_total_ms=median(times["binary"]), pgm_total_ms=median(times["pgm_eps64"]),
                               pgm_build_ms=median(build), paired_saving_ms=median(deltas),
                               min_saving_ms=min(deltas), max_saving_ms=max(deltas),
                               pgm_wins=sum(x > 0 for x in deltas)))
    with (HERE / "build_seek_summary.csv").open("w", encoding="utf-8", newline="") as dst:
        writer = DictWriter(dst, result[0].keys())
        writer.writeheader()
        writer.writerows(result)
    for row in result:
        print(row)


if __name__ == "__main__":
    main()
