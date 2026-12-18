"""Replay the frozen selector with PGM masked, retaining the recorded decision fee."""
import csv
from collections import Counter
from pathlib import Path
from statistics import mean

ROOT = Path(__file__).resolve().parents[1] / "rank-rbs-16m"
DB = ("sqlite", "duckdb", "postgres")
CAPS = (4096, 8192, 16384, 32768, 65536)
END = 16_000_000


def read(path):
    with path.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def replay():
    results = []
    for e in DB:
        for d in ("facebook", "books", "wikipedia", "osm_cellids"):
            for i in range(4):
                p = ROOT / e / d / str(i)
                arms = {(int(r["queries"]), r["arm"]): r for r in read(p / "candidates.csv")}
                for rec in read(p / "rank.csv"):
                    cap, h = int(rec["cap_bytes"]), int(rec["queries"])
                    if rec["policy"] != "rank" or cap not in CAPS:
                        continue
                    sparse = float(rec["sparse_delta_ns"])
                    pgm = float(rec["pgm_delta_ns"])
                    radix = float(rec["rbs_delta_ns"]) + float(rec["rbs_margin_ns"])
                    base = {"binary": 0, "sparse" + rec["stride"]: sparse}
                    full = dict(base)
                    if float(rec["size_estimate"]) <= cap:
                        full["pgm64"] = pgm
                    for subset in (base, full):
                        subset["rbs" + rec["rbs_bits"]] = radix
                    pick, no_pgm = (min(s, key=s.get) for s in (full, base))
                    assert pick == rec["requested"]
                    if pick != "pgm64":
                        assert pick == no_pgm
                    fee = int(rec["decision_ns"])
                    rejected = int(arms[h, pick]["index_bytes"]) > cap
                    assert not rejected or pick == "pgm64"
                    waste = int(arms[h, "pgm64"]["setup_ns"]) if rejected else 0
                    def cost(candidate):
                        arm = arms[h, candidate]
                        assert int(arm["index_bytes"]) <= cap
                        assert arm["checksum"] == arms[h, "binary"]["checksum"]
                        return (int(arm["total_ns"]) + fee) / 1e6
                    results.append(dict(e=e, d=d, i=i, cap=cap, h=h, pick=pick, alt=no_pgm,
                                        reject=rejected, current=cost("binary" if rejected else pick)+waste/1e6,
                                        masked=cost(no_pgm), retry=cost(no_pgm if rejected else pick)+waste/1e6))
    assert len(results) == 2400
    validated = read(ROOT / "tables/cells.csv")
    orig = {(r["engine"], r["dataset"], int(r["cap_bytes"]), int(r["queries"])): float(r["estimator_ms"])
            for r in validated if r["policy"] == "rank_fast" and r["budget"] != "matched"}
    assert len(orig) == 600
    for key, expected in orig.items():
        times = [r["current"] for r in results if (r["e"], r["d"], r["cap"], r["h"]) == key]
        assert len(times) == 4 and abs(mean(times) - expected) < 1e-6
    return results


def compare(rows, variant="current", ref="masked"):
    def cost(items, key):
        return sum(r[key] for r in items)
    a, b = (cost(rows, key) / 4 for key in (variant, ref))
    reps = [[r for r in rows if r["i"] == i] for i in range(4)]
    wins = sum(cost(g, variant) < cost(g, ref) for g in reps)
    return f"{100*(1-a/b):+.2f}% ({wins}/4) {b-a:+.2f} ms"


if __name__ == "__main__":
    results = replay()
    for e in DB:
        at_end = [r for r in results if r["e"] == e and r["h"] == END]
        print(e, Counter(r["alt"] for r in at_end if r["pick"] == "pgm64"))
        for cap in CAPS[:3]:
            print(cap//1024, "KiB Facebook+Books", compare([r for r in at_end if r["cap"] == cap and r["d"] in ("facebook", "books")]))
        print("all", compare(at_end))
        print("next vs masked", compare(at_end, "retry"))
        print("next vs current", compare(at_end, "retry", "current"))
        print("6 feasible", compare([r for r in at_end if r["pick"] == "pgm64" and not r["reject"]]))
