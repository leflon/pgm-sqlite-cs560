"""Run serial paired live trials in the two 16M cells that rejected PGM."""
import csv
from pathlib import Path
from statistics import mean, median
import subprocess
import sys

root = Path(__file__).resolve().parent
repo = root.parents[1]
engines = {"sqlite": "SQLite", "duckdb": "DuckDB", "postgres": "PostgreSQL"}


def read(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def run():
    for engine in engines:
        folder = "postgres-release" if engine == "postgres" else "engine-release"
        exe = repo / "build" / folder / ("reuse_" + engine + ".exe")
        for rep in range(4):
            seed = 96500 + 2*rep
            for k in ((4, 8) if rep < 2 else (8, 4)):
                policies = ("binary", "next")
                if (rep + (k == 8)) % 2:
                    policies = policies[::-1]
                for policy in policies:
                    out = root / engine / str(k) / str(rep) / policy
                    cmd = [exe, "--source", "data/wiki_ts_200M_uint64", "--rows", "1000000",
                           "--seed", str(seed), "--repeats", "1", "--horizons", "16000000",
                           "--batch-size", "512", "--rank-model", "models/rank-rbs/rank.tsv",
                           "--budget-bytes", str(k*1024), "--output-dir", out]
                    if policy == "binary":
                        cmd.extend(["--rank-fallback", "binary"])
                    subprocess.run(cmd, check=True, cwd=repo, stdout=subprocess.DEVNULL)
                print(engine, rep, k, "KiB", flush=True)


def report():
    md = ["# PGM이 메모리 상한을 초과했을 때의 실제 실행 시간", "",
          "Wikipedia 100만 키에서 1,600만 회를 조회했다. 같은 seed로 기존 Binary 복귀와 새 차순위 선택을 번갈아 실행했다. "
          "각 조건을 4회 측정했고, 반복마다 실제 PGM을 구축한 뒤 버리고 선택한 대안으로 전체를 조회했다.",
          "", "단위는 ms다. 결정, 실패한 PGM 구축 및 해제, 대안 구축, 조회를 모두 포함했다. 절감률은 Binary 복귀 대비 총시간 감소율이다.",
          "", "| DB | 상한 | 차순위 | Binary 복귀 | 차순위 복귀 | 절감률 | 반복별 절감률 중앙값 | 승수 |",
          "|---|---:|---|---:|---:|---:|---:|---:|"]
    for engine, name in engines.items():
        for k in (4, 8):
            pairs = []
            arm = "rbs10" if k == 4 else "rbs11"
            for rep in range(4):
                raw = read(repo / "results/rank-rbs-16m" / engine / "wikipedia" / str(rep) / "candidates.csv")
                expected, = {r["checksum"] for r in raw if r["queries"] == "16000000"}
                times = []
                for policy in ("binary", "next"):
                    row, = read(root / engine / str(k) / str(rep) / policy / "rank_live.csv")
                    assert row["requested"] == "pgm64" and row["chosen"] == row["on_pgm_reject"]
                    assert row["chosen"] == ("binary" if policy == "binary" else arm)
                    assert int(row["eval_seed"]) == 96501 + 2*rep and row["checksum"] == expected
                    assert int(row["index_bytes"]) == (0 if policy == "binary" else 1024*k)
                    assert int(row["cap_bytes"]) == 1024*k and row["queries"] == "16000000"
                    assert int(row["batch_size"]) == 512 and int(row["statements"]) == 31250
                    total = int(row["total_ns"])
                    assert total == sum(int(row[stage+"_ns"]) for stage in ("decision", "setup", "read"))
                    times.append(total/1e6)
                pairs.append(times)
            base, new = map(mean, zip(*pairs))
            gains = [100*(1-b/a) for a, b in pairs]
            md.append(f"| {name} | {k} KiB | {arm.upper()} | {base:,.2f} | {new:,.2f} | "
                      f"{100*(1-new/base):+.2f}% | {median(gains):+.2f}% | {sum(x>0 for x in gains)}/4 |")
    md.extend(["", "한 SQL에 512건씩 31,250번 실행했다. 중간 측정점이 없으므로 이전 누적 실험의 31,254번과 차이가 있다. "
               "모든 실행에서 기존 1,600만 회 결과와 checksum이 일치했다. "
               "이 표는 PGM이 거부된 두 조건을 대상으로 하며 다른 데이터와 상한은 포함하지 않는다."])
    (root / "RESULTS.ko.md").write_text("\n".join(md)+"\n", encoding="utf-8")
    print("\n".join(md[6:-2]))


if __name__ == "__main__":
    if "--report-only" not in sys.argv:
        run()
    report()
