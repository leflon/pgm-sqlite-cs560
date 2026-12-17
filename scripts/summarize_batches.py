"""Compare serial runs at common checkpoints without adding cumulative times."""
import argparse
import json
from pathlib import Path
from statistics import mean

from run_metadata_study import require
from summarize_budget_study import BUDGETS, DATASETS, pct
from summarize_rank_study import analyze
from summarize_strategy_reuse import rows_by_key


ENGINES = {"sqlite": "SQLite", "postgres": "PostgreSQL", "duckdb": "DuckDB"}
ARMS = {"binary": "Binary", "pgm64": "PGM", "sparse": "Sparse", "rbs": "RBS"}


def load_runs(roots, long_scalar=()):
    cases, reference, signatures = {}, None, {}
    for root in [*roots, *long_scalar]:
        m = json.loads((root / "run.json").read_text(encoding="utf-8"))
        engine, batch = m["engine"], m.get("batch_size", 1)
        require(m["datasets"] == DATASETS["all"] and m["jobs"] == 1, f"{root}: expected four serial datasets")
        cells, _, shared = analyze(root)
        seed, jobs, samples, fingerprints, fits, size = shared
        spec = seed, jobs, samples, fits, m["repeats"], m["cpu"], m["platform"]
        require(spec == reference or reference is None, f"{root}: different inputs, machine or model")
        reference = spec
        require(size == batch, "batch mismatch")
        supplement = root in long_scalar
        require(not supplement or (batch == 1 and 4_000_000 in m["horizons"]),
                f"{root}: expected a 4M scalar run")
        horizons = [h for h in m["horizons"] if not supplement or h > 10_000]
        policy = "rank_fast" if m["rank_fit"].get("fast_quartile") else "rank_all"
        by_cell = {(c["queries"], c["budget"], c["dataset"]): c for c in cells if c["policy"] == policy}
        for h in horizons:
            key = engine, batch, h
            require(key not in cases, f"duplicate measurements for {key}")
            cases[key] = (by_cell, {})
        for (name, rep), (fingerprint, features) in fingerprints.items():
            folder = root / name / str(rep)
            rows = rows_by_key(folder / "candidates.csv", ("queries", "arm"))
            decisions = rows_by_key(folder / "rank.csv", ("policy", "queries", "cap_bytes"))
            for (h, arm), signature in fingerprint.items():
                k = name, rep, h, arm
                require(signatures.setdefault(k, (features, signature)) == (features, signature),
                        f"{root}: probe checksum, index size, order or data changed for {k}")
            for h in horizons:
                cases[engine, batch, h][1][name, rep] = rows, decisions
    return cases, reference[4]


def measurements(case, h, budget, repeats):
    cells, records = case
    costs = {a: [0] * repeats for a in ("binary", "pgm64", "sparse", "selector")}
    if all(cells[h, budget, name].get("rbs_bits") for name, _ in records):
        costs["rbs"] = [0] * repeats
    eligible = True
    for (name, rep), (rows, decisions) in records.items():
        c = cells[h, budget, name]
        eligible &= bool(c["pgm_eligible"])
        pick = decisions["rank", str(h), str(c["cap_bytes"])]
        candidates = {"binary": rows[str(h), "binary"], "pgm64": rows[str(h), "pgm64"],
                      "sparse": rows[str(h), "sparse" + str(c["sparse_stride"])]}
        if c.get("rbs_bits"):
            candidates["rbs"] = rows[str(h), "rbs" + str(c["rbs_bits"])]
        for arm, record in candidates.items():
            if arm in costs:
                costs[arm][rep] += int(record["total_ns"])
        costs["selector"][rep] += (int(candidates[c["chosen"]]["total_ns"]) + int(pick["decision_ns"])
                                    + int(c["fallback"]) * int(candidates["pgm64"]["setup_ns"]))
    if not eligible:
        del costs["pgm64"]
    best = min((k for k in costs if k != "selector"), key=lambda k: mean(costs[k]))
    wins = sum(a < b for a, b in zip(costs["selector"], costs[best]))
    return pct(mean(costs["selector"]), mean(costs[best])), wins, best


def signed(value):
    return f"{value:+.2f}%" if abs(value) >= 0.005 else "≈0%"


def report(roots, long_scalar=()):
    cases, reps = load_runs(roots, long_scalar)
    order = sorted(cases, key=lambda k: (list(ENGINES).index(k[0]), k[1], k[2]))
    out = ["# 단독 실행과 batched lookup 결과", "",
           f"각 데이터의 정렬된 키 100만 개에서 같은 순서로 조회했다. 실험은 한 번에 하나씩 실행했고 조건마다 {reps}회 반복했다.",
           "단건은 기존 SQL을 사용했다. Batch는 여러 키를 SQL 한 번에 전달하고, 중복 요청과 중복 행도 그대로 반환했다.",
           "1만 건을 넘는 단건 결과는 별도 장기 실험에서 가져왔다." if long_scalar else "",
           "각 측정 지점에서 남은 키도 즉시 조회했다. 표에 없는 조건은 미측정이다.", "",
           "## 1만 조회에서 키 하나를 읽는 시간", "",
           "단위는 ns/건이다. 네 데이터의 평균이며 인덱스 구축은 제외했다. 키를 묶고 SQL을 실행해 결과를 읽는 시간을 포함했다.",
           "Sparse의 예산은 16 KiB다. 각 배수는 같은 DB와 같은 전략의 단건 시간 ÷ 묶음 시간이다.", "",
           "| DB | 키/SQL | SQL 실행 수 | Binary | Sparse | PGM |",
           "|---|---:|---:|---:|---:|---:|"]
    reads = {}
    for e, size, h in order:
        if h != 10_000:
            continue
        _, trials = cases[e, size, h]
        values = []
        for arm in ("binary", "sparse489", "pgm64"):
            rows = [data[str(h), arm] for data, _ in trials.values()]
            n, = {int(r.get("statements", h)) for r in rows}
            t = mean(int(r["read_ns"]) for r in rows) / h
            reads[e, size, arm] = t
            factor = f" ({reads[e, 1, arm]/t:.2f}×)" if size > 1 and (e, 1, arm) in reads else ""
            values.append(f"{t:,.1f}" + factor)
        out.append(f"| {ENGINES[e]} | {size} | {n:,} | " + " | ".join(values) + " |")
    if not any(h == 4_000_000 for _, _, h in cases):
        return "\n".join(out) + "\n"
    out += ["", "## 400만 조회에서 PGM과 같은 메모리 상한의 Sparse 비교", "",
            "구축과 조회를 합친 평균 시간의 증감률이다. 음수면 PGM이 빠르다. 괄호 안은 PGM이 빨랐던 횟수다.", "",
            "| DB | 키/SQL | Facebook | Wikipedia | Books | OSM CellIDs |",
            "|---|---:|---:|---:|---:|---:|"]
    for e, size, h in order:
        if h != 4_000_000:
            continue
        cells, _ = cases[e, size, h]
        values = []
        for name in ("facebook", "wikipedia", "books", "osm_cellids"):
            c = cells[h, "matched", name]
            values.append(f"{signed(c['pgm_vs_sparse_pct'])} ({c['pgm_wins_vs_sparse']}/{reps})")
        out.append(f"| {ENGINES[e]} | {size} | " + " | ".join(values) + " |")
    out += ["", "## 400만 조회에서 estimator와 최속 고정 전략 비교", "",
            "네 데이터의 총시간을 합산했다. 각 예산을 지키는 고정 전략 중 가장 빠른 전략과 비교했다.",
            "Estimator는 단건 학습 모델을 그대로 썼다. 선택한 후보의 실측 시간에 선택 비용과 폐기한 구축 비용을 더했다.",
            "음수면 estimator가 빠르다. 괄호 안은 estimator가 빨랐던 횟수다.", "",
            "| DB | 키/SQL | 4 KiB | 8 KiB | 16 KiB | 32 KiB | 64 KiB |",
            "|---|---:|---:|---:|---:|---:|---:|"]
    for e, size, h in order:
        if h == 4_000_000:
            values = []
            for budget in BUDGETS[1:]:
                delta, wins, _ = measurements(cases[e, size, h], h, budget, reps)
                values.append(f"{signed(delta)} ({wins}/{reps})")
            out.append(f"| {ENGINES[e]} | {size} | " + " | ".join(values) + " |")
    out += ["", "### 16 KiB에서 데이터별 시간 차이 · 400만 조회", "",
            "Estimator 시간에서 Sparse 고정 시간을 뺐다. 단위는 ms다. 음수면 estimator가 빠르다.",
            "각 칸에 모델이 선택한 전략을 함께 표시했다.", "",
            "| DB | 키/SQL | Facebook | Wikipedia | Books | OSM CellIDs |",
            "|---|---:|---:|---:|---:|---:|"]
    for e, size, h in order:
        if h != 4_000_000:
            continue
        cells, _ = cases[e, size, h]
        values = []
        for name in ("facebook", "wikipedia", "books", "osm_cellids"):
            row = cells[h, "16KiB", name]
            delta = row["estimator_ms"] - row["sparse_ms"]
            values.append(f"{delta:+.2f} ({ARMS[row['chosen']]})")
        out.append(f"| {ENGINES[e]} | {size} | " + " | ".join(values) + " |")
    out += ["", "## 16 KiB에서 조회량별 estimator 결과", "",
            "같은 방식으로 비교했다. 각 칸에 비교 기준인 최속 고정 전략을 함께 표시했다. —는 미측정이다.", "",
            "| DB | 키/SQL | 1만 | 100만 | 150만 | 200만 | 400만 |", "|---|---:|---:|---:|---:|---:|---:|"]
    for e, size in dict.fromkeys((e, size) for e, size, _ in order):
        values = []
        for h in (10_000, 1_000_000, 1_500_000, 2_000_000, 4_000_000):
            if (e, size, h) not in cases:
                values.append("—")
                continue
            delta, _, best = measurements(cases[e, size, h], h, "16KiB", reps)
            values.append(f"{signed(delta)} ({ARMS[best]})")
        out.append(f"| {ENGINES[e]} | {size} | " + " | ".join(values) + " |")
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=Path, nargs="+", required=True)
    parser.add_argument("--long-scalar", type=Path, nargs="+", default=[],
                        help="take scalar checkpoints above 10K from separate 4M runs")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    text = report(args.runs, args.long_scalar)
    args.output.parent.mkdir(exist_ok=True, parents=True)
    args.output.write_text(text, encoding="utf-8")
