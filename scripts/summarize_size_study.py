"""Validate paired SQL runs and summarize elapsed time by snapshot and stream size."""
import argparse
from collections import Counter
from pathlib import Path

from summarize_online_study import CAPS, DB, NAMES, load, require
from summarize_strategy_reuse import rows_by_key

SIZES = (100_000, 250_000, 500_000, 1_000_000, 2_000_000, 4_000_000)
POLICIES = ("online", "reference", "rbs", "known")


def validate(root, sizes):
    runs = {}
    shared = None
    binaries = {}
    for n in sizes:
        expected = None
        for e in DB:
            folder = root / str(n) / e
            m, data, primary = load(folder)
            _, _, reference = load(folder, "reference")
            require(m["engine"] == e and m["rows"] == n and set(m["datasets"]) == set(NAMES),
                    f"wrong snapshot or engine at {folder}")
            common = {key: m.get(key) for key in ("inputs", "model_sha256", "reference_sha256", "seed",
                                                   "horizons", "batch_size", "repeats", "cpu", "platform", "caps")}
            require(shared is None or shared == common, "inconsistent experiment inputs")
            shared = common
            hashes = (m["exe_sha256"], m.get("module_sha256"))
            require(binaries.setdefault(e, hashes) == hashes, "binary changed")
            require(expected is None or expected == (primary, reference),
                    f"different choices, execution order or checksums across engines at {n}")
            expected = primary, reference
            runs[n, e] = data
    return m, runs


def rates(cells):
    totals = {p: sum(int(row[p]["total_ns"]) for row in cells) for p in POLICIES}
    def saved(p, base):
        return 100 * (1 - totals[p] / totals[base])
    return (saved("online", "rbs"), saved("reference", "rbs"), saved("online", "reference"),
            saved("known", "rbs"))


def breakdown(m, runs, sizes):
    caps = m.get("caps", CAPS)
    nrep = m["repeats"]
    stops = m["horizons"]
    def collect(n, h, engines=DB, reps=range(nrep)):
        return [runs[n, e][d, c, h, i] for e in engines for d in NAMES for c in caps for i in reps]

    out = [f"인덱스 상한 {', '.join(str(c//1024) for c in caps)} KiB. "
           f"SQL당 {m['batch_size']}회 조회, 조건당 {nrep}회 반복. "
           f"각 행 수에서 DB당 {len(caps)*len(NAMES)}개 조건을 측정했다.", "",
           "## 고정 RBS 대비 크기별 모델의 시간 절감률", "",
           "| 행 수 | " + " | ".join(f"{h:,}회" for h in stops) + " |", "|---:|" + "---:|"*len(stops)]
    for n in sizes:
        vals = [rates(collect(n, h))[0] for h in stops]
        out.append(f"| {n:,} | " + " | ".join(f"{v:+.2f}%" for v in vals) + " |")
    out += ["", "## 고정 RBS 대비 100만 행 모델을 비례 조정한 결과", "",
            "| 행 수 | " + " | ".join(f"{h:,}회" for h in stops) + " |", "|---:|" + "---:|"*len(stops)]
    for n in sizes:
        vals = [rates(collect(n, h))[1] for h in stops]
        out.append(f"| {n:,} | " + " | ".join(f"{v:+.2f}%" for v in vals) + " |")
    out += ["", "## 크기별 모델과 비례 조정 모델의 직접 비교", "",
            "절감률은 비례 조정 모델 기준이다. 승수는 각 DB와 반복에서 모든 조건의 시간을 합산해 비교했다. "
            "선택 수는 동일한 경로를 DB와 반복에 걸쳐 한 번만 센 값이다. B, S, R, P는 각각 Binary, Sparse, RBS, PGM이다.",
            "", "| 행 수 | 조회 수 | 합산 절감 | 승수 | 크기별 B/S/R/P | 비례 B/S/R/P |",
            "|---:|---:|---:|---:|---:|---:|"]
    for n in sizes:
        for h in stops:
            wins = sum(rates(collect(n, h, [e], [i]))[2] > 0 for e in DB for i in range(nrep))
            counts = []
            for p in ("online", "reference"):
                chosen = Counter(row[p]["chosen"].rstrip("0123456789") for row in collect(n, h, ["sqlite"], [0]))
                counts.append("/".join(str(chosen[a]) for a in ("binary", "sparse", "rbs", "pgm")))
            out.append(f"| {n:,} | {h:,} | {rates(collect(n, h))[2]:+.2f}% | {wins}/{len(DB)*nrep} | "
                       f"{counts[0]} | {counts[1]} |")
    out += ["", "## DB별 결과", "",
            "앞의 세 열은 각각 고정 RBS 대비 절감률이다. 사전 선택은 조회 수를 알고 크기별 모델로 한 번 선택했다. "
            "결정 비중은 크기별 모델의 총시간 중 예측과 재평가에 쓴 시간이다.",
            "", "| 행 수 | 조회 수 | SQLite | DuckDB | PostgreSQL | 사전 선택 합산 | 결정 비중 |",
            "|---:|---:|---:|---:|---:|---:|---:|"]
    for n in sizes:
        for h in stops:
            cells = collect(n, h)
            decision = sum(int(r["online"]["decision_ns"]) for r in cells)
            total = sum(int(r["online"]["total_ns"]) for r in cells)
            by_db = " | ".join(f"{rates(collect(n, h, [e]))[0]:+.2f}%" for e in DB)
            out.append(f"| {n:,} | {h:,} | {by_db} | {rates(cells)[3]:+.2f}% | {100*decision/total:.2f}% |")
    return out


def fixed_choices(root, sizes, m, runs):
    out = ["", "## 별도로 측정한 고정 전략", "",
           "각 DB·데이터셋·상한에서 반복 합계가 가장 짧은 전략을 셌다. 행마다 60개 조건이다. "
           "Sparse 간격과 RBS 폭은 상한으로 정했다. PGM은 실제 크기가 상한 이내인 조건만 비교했다. "
           "고정 전략의 순위는 실험이 끝난 후 계산했다.", "",
           "| 행 수 | 조회 수 | Binary | Sparse | RBS | PGM | 동률 | PGM 사용 가능 |",
           "|---:|---:|---:|---:|---:|---:|---:|---:|"]
    stops = m["horizons"][:4]
    allocations = ["", "### PGM ε=64 크기 (bytes)", "",
                   "| 행 수 | " + " | ".join(NAMES.values()) + " |", "|---:|" + "---:|"*len(NAMES)]
    require(not m.get("caps"), "fixed comparison requires the full sweep")
    for n in sizes:
        counts = {h: Counter() for h in stops}
        fits, sizes_by_data = 0, {}
        for e in DB:
            for d in NAMES:
                data = rows_by_key(root / str(n) / e / d / "candidates.csv", ("repeat", "queries", "arm"))
                for cap in CAPS:
                    stride = (n-1)//(cap//8)+1
                    arms = ["binary", f"sparse{stride}", f"rbs{cap.bit_length()-3}", "pgm64"]
                    pgm = int(data["0", str(stops[0]), "pgm64"]["index_bytes"])
                    require(sizes_by_data.setdefault(d, pgm) == pgm, "inconsistent PGM size")
                    fits += int(pgm <= cap)
                    for h in stops:
                        totals = Counter()
                        for i in range(m["repeats"]):
                            online = runs[n, e][d, cap, h, i]["online"]
                            for arm in arms:
                                r = data[str(i), str(h), arm]
                                require(int(r["n"]) == n and all(r[k] == online[k] for k in
                                        ("eval_seed", "batch_size", "statements", "checksum"))
                                        and int(r["total_ns"]) == int(r["read_ns"]) + int(r["setup_ns"]),
                                        "unpaired fixed strategy")
                                if arm == "pgm64":
                                    require(int(r["index_bytes"]) == pgm, "variable allocation")
                                    if pgm > cap:
                                        continue
                                require(int(r["index_bytes"]) <= cap, "fixed strategy exceeded cap")
                                totals[arm.rstrip("0123456789")] += int(r["total_ns"])
                        fastest = [a for a in totals if totals[a] == min(totals.values())]
                        counts[h][fastest[0] if len(fastest) == 1 else "tie"] += 1
        for h, votes in counts.items():
            line = " | ".join(str(votes[k]) for k in ("binary", "sparse", "rbs", "pgm", "tie"))
            out.append(f"| {n:,} | {h:,} | {line} | {fits} |")
        allocations.append(f"| {n:,} | " + " | ".join(f"{sizes_by_data[d]:,}" for d in NAMES) + " |")
    return out + allocations


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sizes", nargs="+", type=int, default=SIZES)
    parser.add_argument("--fixed-root", type=Path, help="additional candidate sweeps on the same seeds")
    args = parser.parse_args()
    m, runs = validate(args.root, args.sizes)
    out = ["# 데이터 크기와 누적 조회 수에 따른 온라인 선택", "",
           "양수는 기준보다 빨랐다는 뜻이다. 각 측정점에서 같은 조건의 시간을 합산하고 100 × (1 − 실험군 / 기준)으로 계산했다. "
           "측정점은 누적값이라 서로 합산하지 않았다. 모델 파일 로딩과 입력 준비는 제외하고 결정, 구축, 전환, SQL 실행을 포함했다.", "",
           "두 온라인 모델은 Binary로 시작하고 최종 조회 수를 모른다. "
           "크기별 모델은 10만·100만·400만 행 중 비율이 가장 가까운 비용표를 쓴다. 동률이면 큰 쪽을 택한다. "
           "비례 조정 모델은 100만 행 비용표만 쓴다. 둘 다 실제 행 수에 맞춰 RBS와 PGM 구축비, PGM 크기, Sparse 간격을 조정한다. "
           "50만·100만 행에서는 두 방식이 같은 비용표를 써서 측정 편차만 남는다.", "",
           "Facebook, Wikipedia, Books, OSM CellIDs에서 일정 간격으로 뽑은 키를 대상으로 균등하게 복원 추출한 hit 조회다. "
           "같은 입력으로 실행 순서를 뒤집어 반복했다. 각 데이터셋의 크기별 표본은 서로 겹친다.", "",
           *breakdown(m, runs, args.sizes)]
    if args.fixed_root:
        out.extend(fixed_choices(args.fixed_root, args.sizes, m, runs))
    args.output.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(args.output)


if __name__ == "__main__":
    main()
