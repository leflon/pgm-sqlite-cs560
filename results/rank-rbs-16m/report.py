"""Build the Korean report from validated runs. Run after summarize_rank_study.py."""
from collections import Counter
import csv
import json
from pathlib import Path
from statistics import mean, median


ROOT = Path(__file__).resolve().parent
DB = {"sqlite": "SQLite", "duckdb": "DuckDB", "postgres": "PostgreSQL"}
DATA = {"facebook": "Facebook", "books": "Books", "wikipedia": "Wikipedia", "osm_cellids": "OSM CellIDs"}
ARM = {"binary": "Binary", "sparse": "Sparse", "pgm64": "PGM", "rbs": "RBS"}
CAPS = (4, 8, 16, 32, 64)
H = (1000, 10000, 100000, 400000, 1000000, 2000000, 4000000, 8000000, 12000000, 16000000)
END = H[-1]
POLICIES = ("rank_fast", "rank_raw_fast", "rank_base_fast")


def read(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def label(h):
    return "1천" if h == 1000 else f"{h // 10000:,}만"


def saving(value, ref):
    return 100 * (1 - value / ref)


def pct(n):
    return f"{n:+.2f}%"


def total(rows, key):
    return sum(float(r[key]) for r in rows)


def verify_prefix(e):
    # Ensure the new workload extends the prior measurement with the same model.
    old = ROOT.parent / "rank-rbs" / ("recheck" if e == "duckdb" else "verified") / e
    new = ROOT / e
    before, after = [json.loads((root / "run.json").read_text(encoding="utf-8")) for root in (old, new)]
    for k in ("engine", "rows", "seed", "repeats", "jobs", "datasets", "sample_sha256", "model_sha256",
              "exe_sha256", "epsilon", "center_unsigned", "batch_size", "rank_fit", *(["module_sha256"] if e == "postgres" else [])):
        assert before[k] == after[k], (e, k)
    assert before["horizons"] == list(H[:5]) and after["horizons"] == list(H)
    raw = {}
    keys = ("dataset", "n", "seed", "repeat", "eval_seed", "queries", "arm", "index_bytes",
            "checksum", "run_order", "batch_size", "statements")
    for d in DATA:
        for i in range(4):
            path = Path(d) / str(i) / "candidates.csv"
            a, b = read(old / path), read(new / path)
            assert [tuple(r[k] for k in keys) for r in a] == [
                tuple(r[k] for k in keys) for r in b if int(r["queries"]) <= 1000000
            ], (e, d, i)
            for r in b:
                raw[d, i, int(r["queries"]), r["arm"]] = r
    return raw


def cells_for(e, validated, raw):
    def key(r):
        return (r["dataset"], int(r["cap_bytes"]) // 1024, int(r["queries"]))

    by = {(r["policy"], *key(r)): r for r in validated
          if r["engine"] == e and r["policy"] in POLICIES and r["budget"] != "matched"}
    assert len(by) == len(DATA) * len(CAPS) * len(H) * len(POLICIES)
    cells = {}
    for d in DATA:
        decisions = {(i, int(rec["queries"]), int(rec["cap_bytes"])): rec
                     for i in range(4) for rec in read(ROOT / e / d / str(i) / "rank.csv")
                     if rec["policy"] == "rank"}
        for c in CAPS:
            for h in H:
                r, simple, base = [by[p, d, c, h] for p in POLICIES]
                r = dict(r, base_ms=base["estimator_ms"], raw_ms=simple["estimator_ms"],
                         simple=simple["chosen"], cap=c, h=h)
                assert int(r["repeats"]) == 4
                r["paired_est"], r["paired_rbs"] = [], []
                for i in range(4):
                    rec = decisions[i, h, c * 1024]
                    assert rec["requested"] == r["requested"]
                    fallback = int(r["fallback"])
                    arm = "binary" if fallback else rec["requested"]
                    fee = int(rec["decision_ns"]) + fallback * int(raw[d, i, h, "pgm64"]["setup_ns"])
                    r["paired_est"].append((int(raw[d, i, h, arm]["total_ns"]) + fee) / 1e6)
                    r["paired_rbs"].append(int(raw[d, i, h, "rbs" + str(r["rbs_bits"])]["total_ns"]) / 1e6)
                assert abs(mean(r["paired_est"]) - float(r["estimator_ms"])) < 1e-6
                assert abs(mean(r["paired_rbs"]) - float(r["rbs_ms"])) < 1e-6
                if r["pgm64_ms"]:
                    p, b = [[int(raw[d, i, h, arm]["total_ns"]) / 1e6 for i in range(4)]
                            for arm in ("pgm64", "rbs" + str(r["rbs_bits"]))]
                    assert abs(mean(p) - float(r["pgm64_ms"])) < 1e-6 and abs(mean(b) - float(r["rbs_ms"])) < 1e-6
                    r.update(gain=saving(mean(p), mean(b)), wins=sum(x < y for x, y in zip(p, b)),
                             med=median(saving(x, y) for x, y in zip(p, b)))
                cells[d, c, h] = r
    return cells


def group(cells, h, ds=DATA, caps=CAPS):
    return [cells[d, c, h] for d in ds for c in caps]


def stats(rows):
    eligible = [r for r in rows if r["pgm64_ms"]]
    deployed = [r for r in rows if r["chosen"] == "pgm64"]
    pgm = [r for r in eligible if r["oracle"] == "pgm64"]
    return dict(
        fit=len(eligible), picks=len(deployed), rejected=sum(int(r["fallback"]) for r in rows),
        faster=sum(r["gain"] > 0 for r in eligible), best=len(pgm),
        hits=sum(r["chosen"] == "pgm64" for r in pgm),
        agree=sum(int(r["optimal_choice"]) for r in rows),
        vs_rbs=saving(total(rows, "estimator_ms"), total(rows, "rbs_ms")),
        vs_base=saving(total(rows, "estimator_ms"), total(rows, "base_ms")),
        vs_raw=saving(total(rows, "estimator_ms"), total(rows, "raw_ms")),
    )


def chosen(r):
    return "PGM→Binary" if int(r["fallback"]) else ARM[r["chosen"]]


def print_stats(e, cells):
    for h in H[4:]:
        rows = group(cells, h)
        s = stats(rows)
        gains = [(r["dataset"], r["cap"], round(r["gain"], 2), r["wins"], r["oracle"])
                 for r in rows if r.get("gain", -1) > 0]
        print(e, label(h), pct(s["vs_rbs"]), pct(s["vs_base"]), pct(s["vs_raw"]), "PGM>RBS", gains)
    print(e, "fastest", Counter(r["oracle"] for r in group(cells, END)))


def table(header, body, left=1):
    def row(items):
        assert len(items) == len(header)
        return "| " + " | ".join(map(str, items)) + " |"
    return "\n".join([row(header), row(["---"] * left + ["---:"] * (len(header) - left)),
                     *(row(line) for line in body)])


def ms(r, field):
    return f'{float(r[field]):,.2f}' if r[field] != "" else "초과"


def per_engine(e, cells):
    def trend(h):
        rows = group(cells, h)
        s = stats(rows)
        return (label(h), *(f"{total(rows, k) / 1e3:.3f}" for k in
                            ("base_ms", "raw_ms", "estimator_ms", "rbs_ms", "sparse_ms", "binary_ms")),
                pct(s["vs_rbs"]), pct(s["vs_base"]))

    def counts(h):
        rows = group(cells, h)
        s = stats(rows)
        return (label(h), s["picks"], s["rejected"], f'{s["faster"]}/{s["fit"]}', s["best"], s["hits"],
                f'{s["agree"]}/20')

    def detail(r):
        return (DATA[r["dataset"]], r["cap"], label(r["h"]),
                *(ms(r, k) for k in ("binary_ms", "sparse_ms", "rbs_ms", "pgm64_ms", "base_ms", "raw_ms", "estimator_ms")),
                chosen(r), ARM[r["oracle"]], pct(r["gain"]) if "gain" in r else "—",
                f'{r["wins"]}/4' if "wins" in r else "—")

    header = ("데이터", "KiB", "조회", "Binary", "Sparse", "RBS", "PGM", "기존", "보정 전", "현재", "현재 선택", "실측 최단", "PGM 절감", "승수")
    parts = [
        "## " + DB[e],
        "### 조회 수별 합계 (초)",
        table(("조회", "기존", "보정 전", "현재", "RBS", "Sparse", "Binary", "현재 vs RBS", "현재 vs 기존"),
              (trend(h) for h in H)),
        "### PGM과 estimator가 맞힌 조건 수",
        table(("조회", "PGM 사용", "초과 후 Binary", "PGM이 RBS보다 빠름", "PGM 최단", "PGM 최단 중 적중", "전체 적중"),
              (counts(h) for h in H)),
        "### 1,600만 회 조건별 시간 (ms)",
        table(header, (detail(r) for r in group(cells, END))),
        f"<details><summary>{DB[e]} 1천~1,200만 회 조건별 시간 180건 (ms)</summary>",
        table(header, (detail(cells[d, c, h]) for d in DATA for c in CAPS for h in H[:-1])),
        "</details>",
    ]
    return "\n\n".join(parts)


def selection(cells):
    def entry(d, h):
        names = [chosen(cells[d, c, h]) for c in CAPS]
        counts = Counter(names)
        assert names == list(counts.elements())
        if len(counts) == 1:
            return next(iter(counts))
        return " / ".join(f"{a} {n}" for a, n in counts.items())

    return table(("조회", *DATA.values()), ((label(h), *(entry(d, h) for d in DATA)) for h in H), left=5)


def summary(e, cells):
    rows = group(cells, END)
    s = stats(rows)
    return (DB[e], f'{s["faster"]}/{s["fit"]}', f'{s["hits"]}/{s["picks"]}', f'{s["agree"]}/20',
            pct(s["vs_rbs"]), pct(s["vs_base"]), pct(s["vs_raw"]))


def pairline(e, r):
    return (DB[e], DATA[r["dataset"]], r["cap"], ms(r, "pgm64_ms"), ms(r, "rbs_ms"),
            pct(r["gain"]), pct(r["med"]), f'{r["wins"]}/4', ARM[r["oracle"]])


def decompose(e, rows):
    deltas = []
    for choice in ("pgm64", "binary", "sparse", "rbs"):
        cells = [r for r in rows if r["chosen"] == choice]
        diff = total(cells, "rbs_ms") - total(cells, "estimator_ms")
        deltas.append(diff)
    return (DB[e], *(f"{v:+,.2f}" for v in (*deltas, sum(deltas))))


def paired(e, rows):
    s = [saving(sum(r["paired_est"][i] for r in rows), sum(r["paired_rbs"][i] for r in rows))
         for i in range(4)]
    return (DB[e], *(pct(v) for v in s), f"{sum(x > 0 for x in s)}/4")


def first_page(all_cells):
    ref = all_cells["sqlite"]
    assert all([(r["requested"], r["chosen"]) for r in items.values()] ==
               [(r["requested"], r["chosen"]) for r in ref.values()] for items in all_cells.values())
    end = {e: group(rows, END) for e, rows in all_cells.items()}
    for rows in end.values():
        assert Counter(r["chosen"] for r in rows) == {"pgm64": 6, "binary": 2, "rbs": 7, "sparse": 5}
        assert all(int(r["fallback"]) for r in rows if r["chosen"] == "binary")
    sizes = []
    for d in DATA:
        dec = read(ROOT / "sqlite" / d / "0" / "rank.csv")
        guess, = {float(r["size_estimate"]) for r in dec if r["policy"] == "rank"}
        sizes.append((DATA[d], f"{guess:,.0f}", f'{int(ref[d, 4, END]["pgm_bytes"]):,}',
                      min(c for c in CAPS if ref[d, c, END]["pgm64_ms"])))
    return [
        "## 1,600만 회 요약",
        "각 DB에서 데이터 4종 × 메모리 상한 5개를 비교했다. PGM이 상한에 들어가는 조건은 14개다. "
        "현재 estimator가 PGM을 실제로 사용하는 6개 조건에서 PGM이 네 후보 중 가장 빨랐던 횟수를 따로 셌다.",
        "기존 estimator는 Binary·Sparse·PGM 중에서 고른다. 보정 전 모델은 RBS까지 네 후보의 예측 시간을 그대로 비교하고, 현재 모델은 RBS에 예측 오차만큼의 비용을 더한다.",
        table(("DB", "PGM이 RBS보다 빠름", "PGM 사용 중 최단", "전체 선택 적중", "현재 vs RBS", "현재 vs 기존", "현재 vs 보정 전"),
              (summary(e, cells) for e, cells in all_cells.items())),
        "절감률은 (비교 대상 시간 − 해당 방법 시간) / 비교 대상 시간이다. **양수면 해당 방법이 빠르다.** "
        "estimator 비교는 20개 조건별 평균 시간의 합으로 계산했다. 실측 최단은 측정 후 선택 정확도를 평가할 때만 썼다.",
        "### 4 KiB에서 조회 수를 늘리면 PGM이 RBS를 앞서나",
        "이 상한에서 PGM이 들어가는 데이터는 Facebook과 Books다. 각 칸은 같은 상한의 RBS 대비 PGM 시간 절감률이고 괄호는 PGM이 이긴 반복 수다.",
        table(("DB", "데이터", *(label(h) for h in H[4:])),
              ((DB[e], DATA[d], *(f'{pct(cells[d, 4, h]["gain"])} ({cells[d, 4, h]["wins"]}/4)' for h in H[4:]))
               for e, cells in all_cells.items() for d in ("facebook", "books")), left=2),
        "### estimator가 PGM을 쓴 곳에서 실제로 빨랐나",
        "단위는 ms다. 절감률은 PGM과 RBS의 4회 평균 시간을 비교한다. 중앙값은 각 반복에서 구한 절감률의 중앙값이고 승수는 PGM이 RBS보다 빨랐던 반복 수다.",
        table(("DB", "데이터", "KiB", "PGM", "RBS", "PGM 절감", "중앙값", "승수", "실측 최단"),
              (pairline(e, r) for e, rows in end.items() for r in rows if r["chosen"] == "pgm64"), left=2),
        "### RBS 고정 대비 어디서 시간을 벌고 잃었나",
        "선택한 전략별로 RBS 고정 시간에서 현재 estimator 시간을 뺀 값의 합이다. 단위는 ms다. 선택과 실패한 구축 비용을 포함했다.",
        table(("DB", "PGM 6건", "PGM→Binary 2건", "Sparse 5건", "RBS 7건", "총 절감"),
              (decompose(e, rows) for e, rows in end.items())),
        "같은 20개 조건을 반복별로 합산한 현재 estimator의 RBS 고정 대비 절감률이다. 네 번의 측정만으로 작은 차이에 의미를 부여하기 어렵다.",
        table(("DB", "1회차", "2회차", "3회차", "4회차", "현재 승수"),
              (paired(e, rows) for e, rows in end.items())),
        "## 조회 수에 따른 선택",
        "세 DB의 선택이 같았다. 각 조회 수를 미리 안다고 가정하고 시작 전에 한 번 고른 결과다. "
        "한 칸의 항목은 4·8·16·32·64 KiB 순이고 숫자는 연속된 상한 수다. 이름만 있으면 다섯 상한 모두 같은 전략을 골랐다.",
        selection(ref),
        "보정 전 모델이 1,600만 회에서 PGM을 고른 곳은 Facebook·Books 4 KiB뿐이다. "
        "현재 모델은 RBS 예측 시간에 구축 오차와 조회 수 × 건당 조회 오차를 더한다. "
        "그 결과 Facebook·Books 8·16 KiB와 Wikipedia 4·8 KiB에서도 PGM을 요청한다.",
        "PGM 크기는 바이트 단위다. Wikipedia의 4·8 KiB에서 크기를 과소평가해 PGM을 선택하면 구축을 마친 뒤 상한 초과를 확인하고 Binary로 돌아간다.",
        table(("데이터", "PGM 예측", "PGM 실측", "사용 가능한 최소 상한 (KiB)"), sizes),
    ]


METHOD = """## 측정 조건과 표 읽는 법

- 데이터별로 정렬된 키 100만 개에서 위치를 복원 균등 추출했다. 모든 조회는 존재하는 키를 찾는다. SQL 한 번에 최대 512개씩 처리했고, 1,600만 회는 중간 측정점에서 자른 batch를 포함해 SQL 31,254회다.
- DB는 한 번에 하나씩 실행했다. 4개 seed(96501·96503·96505·96507)로 측정했고 각 반복에서 모든 후보가 같은 키를 조회했다. 후보 순서를 섞은 뒤 다음 반복에서 뒤집었다. 100만 회 이하도 다시 측정했다. [이전 실험](../rank-rbs/RESULTS.ko.md)과 실행 파일·모델·기존 구간의 결과 checksum 및 실행 순서를 대조했다.
- 각 후보의 시간은 setup 한 번과 그 시점까지의 누적 조회 시간이다. 같은 실행에서 나온 서로 다른 조회 수의 시간은 더하지 않았다. 상한별로 같은 후보가 쓰이면 해당 시간을 공유한다. 반복 4회와 메모리 상한 5개를 독립 표본 20개로 해석할 수 없다.
- 상한은 유지할 보조 인덱스 버퍼에 적용했다. 4·8·16·32·64 KiB 순으로 RBS는 10·11·12·13·14 bit, Sparse는 stride 1954·977·489·245·123을 썼다. PGM은 ε=64로 고정했다. PGM의 실측 크기에 맞춘 상한은 합계에서 뺐다.
- **기존**은 Binary·Sparse·PGM 중 선택한다. **보정 전**은 RBS를 추가해 예측 시간이 가장 짧은 후보를 고른다. **현재**는 RBS의 예상 이득이 학습 단계에서 구한 오차 여유분을 넘어야 RBS를 고른다. 모델은 재학습하지 않았다.
- 실제 DB에서 각 후보를 실행하고 estimator의 선택과 결정 시간도 측정했다. estimator 시간은 선택한 후보의 실측 시간에 결정 비용을 더해 계산했다. 크기 초과 시 PGM 구축비와 Binary 시간을 모두 반영했다. 실행 도중 전략을 바꾸는 실험은 하지 않았다.
- 조건별 표의 '초과'는 PGM이 상한을 넘었다는 뜻이다. 'PGM 절감'과 '승수'의 기준은 같은 상한의 RBS다. '실측 최단'은 상한을 지킨 고정 후보 중 4회 평균 시간이 가장 짧은 방법이다."""


def main():
    rows = read(ROOT / "tables" / "cells.csv")
    assert len(rows) == 3600
    data = {e: cells_for(e, rows, verify_prefix(e)) for e in DB}
    for e, cells in data.items():
        print_stats(e, cells)
    intro = ROOT / "findings.ko.md"
    parts = ["# PGM과 RBS 비교 · 1천~1,600만 회 조회"]
    if intro.exists():
        parts.append(intro.read_text(encoding="utf-8").strip())
    parts.extend(first_page(data))
    parts.append(METHOD)
    parts.extend(per_engine(e, cells) for e, cells in data.items())
    (ROOT / "RESULTS.ko.md").write_text("\n\n".join(parts) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
