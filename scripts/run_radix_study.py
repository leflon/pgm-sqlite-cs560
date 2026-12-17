"""Run the fixed standalone candidates serially and validate paired timings."""
import argparse
import csv
import hashlib
import json
import platform
import subprocess
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from time import monotonic

ROOT = Path(__file__).resolve().parents[1]
DATA = ("facebook", "wikipedia", "books", "osm_cellids")
METHODS = ("binary", "sparse", "pgm", "rbs", "rs")
CAPS = (4, 8, 16, 32, 64)
QUERIES = (400_000, 1_000_000, 4_000_000)
REPS = 10


def read(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def save(path, rows):
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)


def require(ok, message):
    if not ok:
        raise ValueError(message)


def run(exe, out):
    exe = exe.resolve(strict=True)
    out.mkdir(parents=True, exist_ok=False)
    schedule = [(n, cap) for n in reversed(QUERIES) for cap in (64, 4, 16, 8, 32)]
    info = dict(utc_start=datetime.now(timezone.utc).isoformat(),
                executable_sha256=hashlib.sha256(exe.read_bytes()).hexdigest(),
                platform=platform.platform(), processor=platform.processor(),
                schedule_queries_kib=schedule, jobs=1)
    manifest = out / "run.json"
    manifest.write_text(json.dumps(info, indent=2), encoding="utf8")
    subprocess.run([exe, "--self-test"], cwd=ROOT, check=True)
    with (out / "check.csv").open("xb") as f:
        subprocess.run([exe, "--check"], stdout=f, cwd=ROOT, check=True)
    for i, (n, cap) in enumerate(schedule, 1):
        t = monotonic()
        path = out / f"q{n}-k{cap}.csv"
        with path.open("xb") as f:
            subprocess.run([exe, "--bench", str(cap), str(n)], cwd=ROOT, stdout=f, check=True)
        require(len(read(path)) == len(DATA) * len(METHODS) * REPS, f"Incomplete {path}")
        print(f"{i}/{len(schedule)} {path.name} {monotonic()-t:.1f}s", flush=True)
    require(hashlib.sha256(exe.read_bytes()).hexdigest() == info["executable_sha256"],
            "Executable changed during measurement")
    info["utc_end"] = datetime.now(timezone.utc).isoformat()
    manifest.write_text(json.dumps(info, indent=2), encoding="utf8")


def validate(out):
    checked = {}
    for r in read(out / "check.csv"):
        key = r["dataset"], int(r["budget_kib"]), r["method"].split("_")[0]
        require(key not in checked and int(r["rows_checked"]) == 1_000_000, f"Check {key}")
        require(int(r["fits"]) == int(int(r["bytes"]) <= key[1] * 1024), f"Allocation {key}")
        checked[key] = r
    expected = {(d, c, m) for d in DATA for c in CAPS for m in METHODS}
    require(set(checked) == expected, "Incomplete correctness checks")
    series = defaultdict(dict)
    sums, slots = {}, {}
    for n in QUERIES:
        for cap in CAPS:
            path = out / f"q{n}-k{cap}.csv"
            for r in read(path):
                d, rep = r["dataset"], int(r["rep"])
                m = r["method"].split("_")[0]
                ref = checked[d, cap, m]
                key = d, cap, n, m
                require(all(r[k] == ref[k] for k in ("budget_kib", "method", "bytes", "fits")),
                        f"Unexpected configuration {key}")
                require(rep in range(REPS) and rep not in series[key] and
                        int(r["seed"]) == 93201 + 2 * rep, f"Repetition {key} {rep}")
                slot = int(r["slot"])
                require(slot in range(len(METHODS)) and (d, cap, n, rep, slot) not in slots,
                        f"Invalid slot {key} {rep}")
                slots[d, cap, n, rep, slot] = m
                require(int(r["build_ns"]) >= 0, f"Invalid build {key}")
                if r["fits"] == "1":
                    require(int(r["queries"]) == n and int(r["seek_ns"]) > 0, f"Timing {key}")
                    value = int(r["checksum"])
                    require(sums.setdefault((d, n, rep), value) == value, f"Checksum {key} {rep}")
                else:
                    require(r["queries"] == "0" and not r["seek_ns"] and not r["checksum"],
                            f"Oversized candidate timed {key}")
                series[key][rep] = r
    require(set(series) == {(d, c, n, m) for d, c, m in expected for n in QUERIES},
            "Incomplete measurement grid")
    for key, reps in series.items():
        require(Counter(int(r["slot"]) for r in reps.values()) ==
                Counter({i: 2 for i in range(len(METHODS))}), f"Unbalanced order {key}")
    return series


def write_tables(out, stats, pairs):
    cells = {(r["dataset"], r["budget_kib"], r["queries"], r["method"]): r for r in stats}
    names = dict(zip(DATA, ("Facebook", "Wikipedia", "Books", "OSM CellIDs")))
    lines = ["# C++ point lookup 전체 측정값", "",
             "각 수치는 10회 중앙값이다. —는 메모리 상한을 넘긴 경우다. "
             "총시간은 반복마다 구축과 조회 시간을 더한 뒤 중앙값을 구했다.", "",
             "구축비와 조회당 시간은 400만 회 실험에서 가져왔다. "
             "세 조회 횟수의 총시간은 각각 따로 측정했다.", ""]
    for d in DATA:
        lines.extend([f"## {names[d]}", "",
                      "| 상한 KiB | 방법 | 메모리 B | 구축 ms | 조회 ns/건 | 40만 총 ms | 100만 총 ms | 400만 총 ms |",
                      "|---:|---|---:|---:|---:|---:|---:|---:|"])
        for cap in CAPS:
            for m in METHODS:
                r = cells[d, cap, QUERIES[-1], m]
                values = ["—"] * (len(QUERIES) + 2)
                if r["fits"]:
                    values = [f'{r["median_build_ms"]:.4f}', f'{r["median_ns_per_seek"]:.2f}']
                    values += [f'{cells[d,cap,n,m]["median_total_ms"]:.2f}' for n in QUERIES]
                lines.append(f'| {cap} | {r["setting"]} | {int(r["bytes"]):,} | ' +
                             " | ".join(values) + " |")
        lines.append("")
    lines.extend(["## 400만 회에서 PGM과 고정 방법의 비교", "",
                  "양수는 PGM의 시간 절감률, 음수는 PGM이 더 쓴 시간의 비율이다. "
                  "괄호는 같은 seed에서 PGM이 더 빨랐던 횟수다. "
                  "두 방법이 모두 상한 안에 들어간 조건만 비교했다.", "",
                  "| 데이터 | KiB | 비교 대상 | 조회만 | 구축 포함 |",
                  "|---|---:|---|---:|---:|"])
    for r in pairs:
        if r["queries"] != QUERIES[-1]:
            continue
        value = f'{r["saving_pct"]:+.2f}% ({r["pgm_faster_reps"]}/{REPS})'
        if r["metric"] == "seek":
            lines.append(f'| {names[r["dataset"]]} | {r["budget_kib"]} | {r["versus"]} | {value} |')
        else:
            lines[-1] += f" {value} |"
    (out / "tables.ko.md").write_text("\n".join(lines) + "\n", encoding="utf8")


def summarize(out):
    series = validate(out)
    stats, pairs = [], []
    for d in DATA:
        for cap in CAPS:
            for n in QUERIES:
                elapsed = {}
                for m in METHODS:
                    rows = [series[d, cap, n, m][i] for i in range(REPS)]
                    build = [int(r["build_ns"]) for r in rows]
                    fits = int(rows[0]["fits"])
                    line = dict(dataset=d, budget_kib=cap, queries=n, method=m, setting=rows[0]["method"],
                                bytes=rows[0]["bytes"], fits=fits, median_build_ms=median(build)/1e6,
                                median_ns_per_seek="", median_total_ms="")
                    if fits:
                        seek = [int(r["seek_ns"]) for r in rows]
                        total = [b + s for b, s in zip(build, seek)]
                        elapsed[m] = {"seek": seek, "total": total}
                        line.update(median_ns_per_seek=median(seek)/n, median_total_ms=median(total)/1e6)
                    stats.append(line)
                if "pgm" not in elapsed:
                    continue
                for other in (m for m in METHODS if m != "pgm" and m in elapsed):
                    for metric in ("seek", "total"):
                        a, b = elapsed["pgm"][metric], elapsed[other][metric]
                        pairs.append(dict(dataset=d, budget_kib=cap, queries=n, versus=other, metric=metric,
                                          saving_pct=100 * (1 - median(a) / median(b)),
                                          pgm_faster_reps=sum(x < y for x, y in zip(a, b)),
                                          repeats=REPS))
    save(out / "summary.csv", stats)
    save(out / "pairs.csv", pairs)
    write_tables(out, stats, pairs)
    print(f"Validated {len(series)*REPS} rows. {len(pairs)} paired comparisons.")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--exe", type=Path, help="Omit to validate and summarize existing measurements")
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    if args.exe:
        run(args.exe, args.out)
    summarize(args.out)
