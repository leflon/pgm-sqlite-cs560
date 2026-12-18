"""Causal prefix replay using frozen scores from the original batch study."""
import csv
from collections import defaultdict
from pathlib import Path
from statistics import mean

HERE = Path(__file__).resolve().parent
RAW = HERE.parent / "rank-rbs-16m"
DB = {"sqlite": "SQLite", "duckdb": "DuckDB", "postgres": "PostgreSQL"}
DATA = ("facebook", "wikipedia", "books", "osm_cellids")
CAPS = (4096, 8192, 16384, 32768, 65536)


def read(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def decide(rec, cap, rejected):
    # Only frozen predictions at the number of keys already processed.
    if rec is None:
        return "binary", "binary", 0
    scores = {"binary": 0, "sparse" + rec["stride"]: float(rec["sparse_delta_ns"])}
    if float(rec["size_estimate"]) <= cap:
        scores["pgm64"] = float(rec["pgm_delta_ns"])
    scores["rbs" + rec["rbs_bits"]] = float(rec["rbs_delta_ns"]) + float(rec["rbs_margin_ns"])
    primary = min(scores, key=scores.get)
    assert primary == rec["requested"]
    scores.pop("pgm64", None)
    backup = min(scores, key=scores.get)
    return (backup if rejected else primary), backup, int(rec["decision_ns"])


def replay(steps, scores, arms, cap):
    active, failed, done, elapsed = None, False, 0, 0
    history = []
    for end in steps:
        # Arrival of another batch triggers the review. Never pass end to decide.
        want, backup, fee = decide(scores[done] if done else None, cap, failed)
        elapsed += fee
        if want != active:
            active = want
            elapsed += int(arms[active]["setup_ns"])
            if int(arms[active]["index_bytes"]) > cap:
                assert active == "pgm64" and not failed
                failed = True
                active = backup
                elapsed += int(arms[active]["setup_ns"])
            assert int(arms[active]["index_bytes"]) <= cap
        before = int(arms[active][done]) if done else 0
        assert int(arms[active][end]) >= before
        elapsed += int(arms[active][end]) - before
        history.append((end, active, elapsed, failed))
        done = end
    return history


def collect():
    samples = defaultdict(list)
    for db in DB:
        for d in DATA:
            for rep in range(4):
                root = RAW / db / d / str(rep)
                a = defaultdict(dict)
                checks = {}
                for r in read(root / "candidates.csv"):
                    h = int(r["queries"])
                    assert r["batch_size"] == "512" and r["checksum"] == checks.setdefault(h, r["checksum"])
                    arm = a[r["arm"]]
                    for k in ("index_bytes", "setup_ns"):
                        assert arm.setdefault(k, int(r[k])) == int(r[k])
                    arm[h] = int(r["read_ns"])
                recs = read(root / "rank.csv")
                steps = sorted(checks)
                for cap in CAPS:
                    scores = {int(r["queries"]): r for r in recs if r["policy"] == "rank" and int(r["cap_bytes"]) == cap}
                    assert sorted(scores) == steps
                    path = replay(steps, scores, a, cap)
                    for j, (h, active, elapsed, failed) in enumerate(path):
                        # Truncating the stream and hiding the last prediction
                        # must reproduce every earlier decision and total.
                        past = {t: scores[t] for t in steps[:j]}
                        assert replay(steps[:j+1], past, a, cap) == path[:j+1]
                        pick, alt, fee = decide(scores[h], cap, False)
                        if a[pick]["index_bytes"] > cap:
                            fee += a[pick]["setup_ns"]
                            pick = alt
                        known = fee + a[pick]["setup_ns"] + a[pick][h]
                        rbs = a["rbs" + scores[h]["rbs_bits"]]
                        samples[db, h, rep].append((elapsed, known, rbs["setup_ns"] + rbs[h]))
    return samples, steps


def main():
    samples, steps = collect()
    lines = ["# 총조회 수를 숨긴 전략 선택 실험", "",
             "기존 [1,600만 회 실험](../rank-rbs-16m/RESULTS.ko.md)의 후보별 누적 시간을 구간별로 나눠 계산한 추정치다. 실제 DB에서 실행 도중 전략을 바꾼 시간은 측정하지 않았다.",
             "", "처음에는 Binary로 조회한다. 다음 batch가 도착하면 직전 측정점까지 처리한 키 수를 기존 모델의 H에 넣고 다음 구간의 전략을 고른다. 끝나는 시점과 다음 구간 길이는 선택에 쓰지 않는다. 마지막 구간 직전까지의 예측만 남겨 다시 계산해도 경로와 총시간이 같은지 2,400건 모두 확인했다.",
             "", "전략이 바뀔 때마다 새 setup과 누적 조회 시간의 차분을 더했다. 결정 비용은 저장된 모델 실행 시간을 썼다. PGM이 상한을 넘으면 실패한 구축비를 내고 차순위를 선택하며 같은 인덱스 수명 동안 재시도하지 않는다. SQL 세션 해제와 전환 직후의 캐시 효과는 포함하지 못했다.",
             "", "각 행은 데이터 4종 × 상한 5개의 조건별 4회 평균을 더한 시간(ms)이다. 종료를 아는 모델은 처음에 최종 조회 수를 받아 한 번 선택하며, 양쪽 모두 같은 차순위 규칙을 쓴다. 절감률은 양수일 때 종료를 모르는 쪽이 빠르다. 승수는 각 반복에서 20개 조건 합계가 RBS 고정보다 작았던 횟수다. 서로 다른 종료 시점은 같은 스트림의 누적값이다."]
    for db, name in DB.items():
        lines += ["", "## " + name, "", "| 종료 시점 | 종료 모름 | 종료 앎 | RBS 고정 | 종료 앎 대비 절감 | RBS 대비 절감 | 승수 |",
                  "|---:|---:|---:|---:|---:|---:|---:|"]
        for h in steps:
            groups = [samples[db, h, i] for i in range(4)]
            assert all(len(g) == 20 for g in groups)
            totals = [[sum(col) / 1e6 for col in zip(*g)] for g in groups]
            online, known, rbs = map(mean, zip(*totals))
            wins = sum(u < r for u, k, r in totals)
            lines.append(f"| {h:,} | {online:,.2f} | {known:,.2f} | {rbs:,.2f} | "
                         f"{100*(1-online/known):+.2f}% | {100*(1-online/rbs):+.2f}% | {wins}/4 |")
    (HERE / "RESULTS.ko.md").write_text("\n".join(lines)+"\n", encoding="utf-8")
    print("\n".join(lines[9:]))


if __name__ == "__main__":
    main()
