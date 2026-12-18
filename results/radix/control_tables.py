"""Check paired rank results for the independent 4 KiB control and print its tables."""
from pathlib import Path
import sys
from statistics import median

base = Path(__file__).resolve().parent
sys.path.insert(0, str(base.parents[1] / "scripts"))
import run_radix_study as s

def check(source, counts):
    s.CAPS = (4,)
    s.QUERIES = counts
    path = base / source
    s.save(path / "check.csv", [r for r in s.read(base / "compact/check-full.csv") if r["budget_kib"] == "4"])
    results = s.validate(path)
    for (d, cap, q, m), reps in results.items():
        if m == "rbs":
            assert all(r["bytes"] == "4096" and r["method"] == "rbs_implicit_b10" for r in reps.values())
        if q == 16_000_000:
            continue
        original = s.read(base / "serial" / f"q{q}-k4.csv")
        original = [r for r in original if r["dataset"] == d and r["method"].split("_")[0] == m]
        for r in original:
            b = reps[int(r["rep"])]
            assert all(r[c] == b[c] for c in ("seed", "slot", "fits", "queries", "checksum"))
    return results


results = check("compact", (400_000, 1_000_000, 4_000_000))
# Keep the original noisy 1M run untouched and replace the entire condition for reporting.
results.update(check("compact-reuse", (1_000_000, 16_000_000)))
lines = ["# 마지막 offset을 생략한 RBS 대조 실험", "",
         "4 KiB, 10회 중앙값이다. 총시간에는 구축 1회가 포함된다. —는 상한 초과다. "
         "100만 회는 전체 반복을 재측정한 값을 사용했다. 원본은 compact 디렉터리에 남아 있다.", ""]
for d in s.DATA:
    lines += [f"## {d}", "", "| 조회 수 | 방법 | 건당 ns | 구축 ms | 총 ms |", "|---:|---|---:|---:|---:|"]
    for n in (400_000, 1_000_000, 4_000_000, 16_000_000):
        elapsed = {}
        for m in s.METHODS:
            reps = results[d, 4, n, m]
            a = [reps[i] for i in range(10)]
            if a[0]["fits"] == "0":
                lines.append(f"| {n:,} | {m} | — | — | — |")
                continue
            seek = [int(r["seek_ns"]) / n for r in a]
            setup = [int(r["build_ns"]) / 1e6 for r in a]
            total = [int(r["seek_ns"]) / 1e6 + b for r, b in zip(a, setup)]
            elapsed[m] = total
            lines.append(f"| {n:,} | {m} | {median(seek):.2f} | {median(setup):.4f} | {median(total):.2f} |")
        if "pgm" in elapsed:
            print(d, n, [(m, round(median(t), 2), sum(x < y for x,y in zip(elapsed['pgm'], t))) for m,t in elapsed.items()])
    lines.append("")
(base/"compact-reuse/tables.ko.md").write_text("\n".join(lines), encoding="utf8")
