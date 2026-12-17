"""Check online decision traces and compare matched SQL paths at each stop."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from statistics import mean, median

from run_metadata_study import file_hash, require
from summarize_strategy_reuse import read_csv, rows_by_key


DB = {"sqlite": "SQLite", "duckdb": "DuckDB", "postgres": "PostgreSQL"}
NAMES = {"facebook": "Facebook", "wikipedia": "Wikipedia", "books": "Books", "osm_cellids": "OSM CellIDs"}
CAPS = (4096, 8192, 16384, 32768, 65536)
POLICIES = ("online", "known", "rbs")


def load(root, online_policy="online"):
    m = json.loads((root / "run.json").read_text(encoding="utf-8"))
    require(file_hash(root / "rank.tsv") == m["model_sha256"], "model changed")
    policies = POLICIES
    if "reference_sha256" in m:
        require(file_hash(root / "reference.tsv") == m["reference_sha256"], "reference changed")
        policies += ("reference",)
    require(online_policy in ("online", "reference") and online_policy in policies, "unknown online policy")
    trace_file = "rank_switches.csv" if online_policy == "online" else "rank_reference_switches.csv"
    n, batch, stops = m["repeats"], m["batch_size"], m["horizons"]
    caps = tuple(m.get("caps", CAPS))
    require(caps == CAPS or (len(caps) == 1 and caps[0] in CAPS), "invalid budget sweep")
    require(n > 0 and batch > 0 and stops and stops == sorted(set(stops))
            and all(h > 0 and h % batch == 0 for h in stops), "bad checkpoints")
    data, signatures, paths = {}, {}, {}
    for d in m["datasets"]:
        rows = rows_by_key(root / d / "rank_online.csv", ("repeat", "cap_bytes", "queries", "policy"))
        require(len(rows) == n*len(caps)*len(stops)*len(policies), f"{d}: incomplete trial")
        events = defaultdict(list)
        for ev in read_csv(root / d / trace_file):
            i, cap = int(ev["repeat"]), int(ev["cap_bytes"])
            require(0 <= i < n and cap in caps and int(ev["eval_seed"]) == m["seed"]+2*i+1,
                    f"{d}: invalid trace key")
            events[i, cap].append(ev)
        for cap in caps:
            for i in range(n):
                trace = events[i, cap]
                active, start, blocked = "binary", 0, set()
                labels = []
                for ev in trace:
                    after, served, threshold, size, rejected = (int(ev[k]) for k in
                        ("after", "served", "threshold", "index_bytes", "rejected"))
                    arm = ev["requested"]
                    require(ev["from_arm"] == active and 0 < after < stops[-1] and after % batch == 0
                            and served == after-start and 0 < threshold <= served < threshold+batch
                            and arm not in blocked and rejected == int(size > cap)
                            and int(ev["build_ns"]) >= 0, f"{d}: inconsistent transition {ev}")
                    labels.append((after, arm, rejected, size, threshold))
                    if rejected:
                        blocked.add(arm)
                    else:
                        active, start = arm, after
                require(paths.setdefault((d, cap), labels) == labels, f"{d}: seed-dependent transitions")
                slots = []
                last = (0, 0, 0)
                for h in stops:
                    sample = {}
                    for policy in policies:
                        r = rows[str(i), str(cap), str(h), policy]
                        times = [int(r[k]) for k in ("decision_ns", "setup_ns", "read_ns")]
                        require(int(r["eval_seed"]) == m["seed"]+2*i+1 and int(r["batch_size"]) == batch
                                and int(r["statements"]) == h//batch and 0 <= int(r["index_bytes"]) <= cap
                                and min(times) >= 0 and sum(times) == int(r["total_ns"]) > 0,
                                f"{d}: invalid measurement {r}")
                        require(signatures.setdefault((d, i, h), r["checksum"]) == r["checksum"],
                                f"{d}: wrong SQL result")
                        sig = (r["chosen"], r["index_bytes"], r["switches"], r["rejects"], r["run_order"])
                        signatures[d, cap, i, h, policy] = sig
                        slots.append(int(r["run_order"]))
                        sample[policy] = r
                    prefix = [ev for ev in trace if int(ev["after"]) < h]
                    changes = sum(e["from_arm"] != e["requested"] and e["rejected"] == "0" for e in prefix)
                    accepted = prefix[-1] if prefix else None
                    online = sample[online_policy]
                    online["switch_ns"] = sum(int(e["build_ns"]) for e in prefix)
                    timing = tuple(int(online[k]) for k in ("decision_ns", "setup_ns", "read_ns"))
                    require(all(a <= b for a, b in zip(last, timing)), f"{d}: decreasing cumulative time")
                    last = timing
                    require(int(online["switches"]) == changes
                            and int(online["rejects"]) == sum(int(e["rejected"]) for e in prefix)
                            and int(online["setup_ns"]) >= online["switch_ns"]
                            and online["chosen"] == (accepted["requested"] if accepted else "binary")
                            and int(online["index_bytes"]) == (int(accepted["index_bytes"]) if accepted else 0),
                            f"{d}: trace does not explain online measurement")
                    require(sample["rbs"]["chosen"] == f"rbs{cap.bit_length()-3}"
                            and int(sample["rbs"]["index_bytes"]) == cap, f"{d}: invalid fixed RBS")
                    if i:
                        require(sample["known"]["chosen"] == data[d, cap, h, 0]["known"]["chosen"],
                                f"{d}: seed-dependent informed choice")
                    data[d, cap, h, i] = sample
                require(set(slots) == set(range(max(slots)+1)), f"{d}: missing execution slot")
                if i % 2:
                    require(all(a+b == max(slots) for a, b in zip(previous, slots)),
                            f"{d}: paths did not reverse within the repeat pair")
                previous = slots
    return m, data, (paths, signatures)


def totals_for(data, keys, n):
    # One observation per seed, summed over the same dataset/cap cells.
    totals = [[sum(int(data[key + (i,)][p]["total_ns"]) for key in keys) / 1e6
               for p in POLICIES] for i in range(n)]
    online, known, fixed = map(mean, zip(*totals))
    wins = sum(a < b for a, _, b in totals)
    return online, known, fixed, wins


def comparison(data, keys, n):
    online, known, fixed, wins = totals_for(data, keys, n)
    return (f"{online:,.2f} | {known:,.2f} | {fixed:,.2f} | {100*(1-online/known):+.2f}% | "
            f"{100*(1-online/fixed):+.2f}% | {wins}/{n} |")


def diagnostics(runs, paths, stops, n):
    out = ["### 같은 데이터·상한·seed끼리 비교", "",
           "각 짝의 총시간 절감률을 먼저 계산한 뒤 중앙값을 구했다. 위 합계는 긴 실행의 영향을 더 크게 받는다. "
           "체크포인트와 메모리 상한별로 같은 입력을 다시 쓰므로 독립 표본으로 해석하지 않는다.",
           "", "| DB | 비교 대상 | 절감률 중앙값 | 온라인 승수 |",
           "|---|---|---:|---:|"]
    for e, data in runs.items():
        cells = [data[d, cap, stops[-1], i] for d, cap in paths for i in range(n)]
        for p, label in (("rbs", "RBS 고정"), ("known", "사전 선택")):
            rates = [100*(1-int(x["online"]["total_ns"])/int(x[p]["total_ns"])) for x in cells]
            out.append(f"| {DB[e]} | {label} | {median(rates):+.2f}% | {sum(x>0 for x in rates)}/{len(rates)} |")
    if len(stops) > 1:
        out += ["", "### 같은 RBS를 쓴 구간의 시간 편차", "",
                f"마지막 두 측정점({stops[-2]:,}→{stops[-1]:,}회) 사이에 온라인이 전환 없이 고정 방식과 같은 RBS로 조회한 경우만 골랐다. "
                "같은 입력에서도 실행 시점이나 캐시 상태에 따라 차이가 생길 수 있다. 절대 차이율은 조회 시간 차이의 절댓값을 고정 RBS 조회 시간으로 나눈 값이다.",
                "", "| DB | 비교 쌍 | 절대 차이율 중앙값 | 차이가 5%를 넘은 쌍 |", "|---|---:|---:|---:|"]
        for e, data in runs.items():
            diffs = []
            for d, cap in paths:
                for i in range(n):
                    a, b = [data[d, cap, h, i] for h in stops[-2:]]
                    if a["online"]["chosen"] == b["online"]["chosen"] == b["rbs"]["chosen"] and (
                            a["online"]["setup_ns"] == b["online"]["setup_ns"]):
                        x, y = (int(b[p]["read_ns"])-int(a[p]["read_ns"]) for p in ("online", "rbs"))
                        if y > 0:
                            diffs.append(abs(100*(1-x/y)))
            if diffs:
                out.append(f"| {DB[e]} | {len(diffs)} | {median(diffs):.2f}% | {sum(v>5 for v in diffs)} |")
    return out


def report(roots):
    runs, shared = {}, None
    for root in roots:
        m, data, (paths, signatures) = load(root)
        e = m["engine"]
        common = {k: m[k] for k in ("datasets", "inputs", "seed", "repeats", "horizons", "rows",
                                    "model_sha256", "batch_size", "platform", "cpu")}
        common["reference_sha256"] = m.get("reference_sha256")
        require(e in DB and e not in runs and (shared is None or shared == (common, paths, signatures)),
                f"{root}: duplicate engine or differing inputs, model, order, decisions or checksums")
        shared = (common, paths, signatures)
        runs[e] = data
    n, stops = m["repeats"], m["horizons"]
    representative = next(iter(runs.values()))
    version = (root / "rank.tsv").read_text(encoding="ascii").split()[0]
    header = "온라인 | 사전 선택 | RBS 고정 | 사전 선택 대비 절감 | RBS 대비 절감 | RBS 대비 승수 |"
    line = "---:|---:|---:|---:|---:|---:|"
    out = ["# 총조회 수를 모르는 온라인 인덱스 선택", "",
           f"온라인과 사전 선택 모두 같은 비용 모델 `{version}`을 썼다. "
           + ("PGM, Sparse, RBS의 구축 비용과 조회 비용에 각각 교차 검증 MAE를 더했다. Binary는 비교 기준이다."
              if version == "rank-rbs-v3" else "두 방식의 차이는 총조회 수를 미리 아는지 여부다."), "",
           f"데이터별로 정렬된 키 {m['rows']:,}개에서 균등하게 복원 추출했다. 한 SQL에 {m['batch_size']:,}건을 조회했다. "
           f"각 DB에서 {len(paths)}개 조건을 {n}회씩 측정했다. 홀수·짝수 회차에서 실행 순서를 뒤집었다.",
           "", "- **온라인**은 Binary로 시작한다. 현재 전략으로 처리한 키 수에 새 전략의 건당 예상 절감 시간을 곱한다. 이 값이 새 인덱스의 예상 구축 시간에 도달하면 다음 SQL 직전에 교체하고 키 수를 0으로 초기화한다.",
           "- **사전 선택**은 최종 조회 수를 미리 받아 처음에 한 번 선택한다. 두 방식 모두 어느 전략이 실제로 가장 빠른지는 모른다.",
           "- **RBS 고정**은 메모리 상한에 맞는 폭을 사용한다. 상한은 유지하는 인덱스 크기에 적용한다.",
           "", "시간은 ms다. 초기 setup, 결정, 전환과 실패한 구축, SQL 조회를 포함한다. 입력 생성과 정답 검증은 제외했다. "
           "양수는 온라인이 빠르다는 뜻이다. 같은 seed의 조건별 시간을 합산한 뒤 반복 평균으로 절감률을 계산했다. 누적 측정점끼리는 더하지 않았다.",
           "", "고정 RBS와 사전 선택이 같은 인덱스를 사용하면 SQL 측정값을 공유하고 사전 선택의 결정 시간만 별도로 더했다. "
           "온라인은 별도 세션에서 직접 측정했다. 승수는 온라인의 총시간이 고정 RBS보다 짧았던 반복 횟수다.",
           "", f"## {stops[-1]:,}회 합계", "", "| DB | " + header, "|---|" + line]
    for e, data in runs.items():
        keys = [(d, cap, stops[-1]) for d, cap in paths]
        out.append(f"| {DB[e]} | {comparison(data, keys, n)}")
    out += ["", "## 조회 수별 고정 RBS 대비 시간 절감률", "",
            "| 누적 조회 수 | " + " | ".join(DB[e] for e in runs) + " |", "|---:|" + "---:|"*len(runs)]
    for h in stops:
        keys = [(d, cap, h) for d, cap in paths]
        rates = []
        for data in runs.values():
            online, _, fixed, _ = totals_for(data, keys, n)
            rates.append(f"{100*(1-online/fixed):+.2f}%")
        out.append(f"| {h:,} | " + " | ".join(rates) + " |")
    out += ["", "### 마지막 시점의 반복별 절감률", "",
            "| DB | 기준 | " + " | ".join(f"{i+1}회차" for i in range(n)) + " |", "|---|---|" + "---:|"*n]
    for e, data in runs.items():
        for p, label in (("rbs", "RBS 고정"), ("known", "사전 선택")):
            rates = []
            for i in range(n):
                rows = [data[d, cap, stops[-1], i] for d, cap in paths]
                before = sum(int(r[p]["total_ns"]) for r in rows)
                after = sum(int(r["online"]["total_ns"]) for r in rows)
                rates.append(f"{100*(1-after/before):+.2f}%")
            out.append(f"| {DB[e]} | {label} | " + " | ".join(rates) + " |")
    out += [""] + diagnostics(runs, paths, stops, n)
    out += ["", "## 조회 수에 따라 온라인이 선택한 전략", "",
            "각 시점에서 마지막 조회를 처리한 전략별 조건 수다. ‘일치’는 사전 선택과 같은 전략을 쓴 조건 수다. "
            "같은 비용 모델을 쓰므로 전략이 일치해도 최단 시간인지는 알 수 없다. 전환 기록은 모든 DB와 반복에서 같았다. "
            "전환과 거부는 한 반복에서 모든 데이터와 상한을 합산했다.",
            "", "| 누적 조회 수 | Binary | Sparse | RBS | PGM | 일치 | 누적 전환 | 누적 거부 |",
            "|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for h in stops:
        cells = [representative[d, c, h, 0] for d, c in paths]
        same = sum(x["online"]["chosen"] == x["known"]["chosen"] for x in cells)
        switches = sum(int(x["online"]["switches"]) for x in cells)
        rejects = sum(int(x["online"]["rejects"]) for x in cells)
        counts = Counter(x["online"]["chosen"].rstrip("0123456789") for x in cells)
        out.append(f"| {h:,} | {counts['binary']} | {counts['sparse']} | {counts['rbs']} | "
                   f"{counts['pgm']} | {same}/{len(cells)} | {switches} | {rejects} |")
    out += ["", "## 온라인에서 추가로 든 시간", "",
            "최종 시점까지 한 조건에서 누적한 시간을 조건·반복 전체에서 중앙값으로 요약했다. "
            "결정 시간에는 최초 모델 계산과 전환 시의 재평가가 들어간다. 일반적인 batch 경계 확인은 조회 시간에 포함했다. "
            "전환 시간은 최초 세션 구축을 제외하고 거부와 복귀를 포함했다.",
            "", "| DB | 결정 (µs) | 전환 (ms) |", "|---|---:|---:|"]
    for e, data in runs.items():
        rows = [data[d, c, stops[-1], i]["online"] for d, c in paths for i in range(n)]
        decision = median(int(r["decision_ns"]) for r in rows) / 1e3
        build = median(r["switch_ns"] for r in rows) / 1e6
        out.append(f"| {DB[e]} | {decision:.2f} | {build:.3f} |")
    out += ["", "## 온라인 전환 기록", "",
            "숫자는 교체 직전에 처리한 누적 키 수다. 같은 시점의 기록이 두 개면 크기 초과 후 대체 인덱스를 다시 구축했다. "
            "세션 안에서 교체하며 처음부터 보유하던 Binary는 전환 횟수에서 제외한다.",
            "", "| 데이터 | KiB | 순서 | 전환 | 거부 |", "|---|---:|---|---:|---:|"]
    for (d, cap), events in paths.items():
        path = "Binary" + "".join(f" → {h:,} {arm}" + ("(초과)" if reject else "")
                                 for h, arm, reject, _, _ in events)
        final = representative[d, cap, stops[-1], 0]["online"]
        out.append(f"| {NAMES[d]} | {cap//1024} | {path} | {final['switches']} | {final['rejects']} |")
    for e, data in runs.items():
        out += ["", "## " + DB[e], "", "| 누적 조회 수 | " + header, "|---:|" + line]
        for h in stops:
            out.append(f"| {h:,} | " + comparison(data, [(d, c, h) for d, c in paths], n))
        out += ["", "### 마지막 측정점의 조건별 평균", "", "| 데이터 | KiB | " + header, "|---|---:|" + line]
        for d, c in paths:
            out.append(f"| {NAMES[d]} | {c//1024} | " + comparison(data, [(d, c, stops[-1])], n))
        out += ["", "<details><summary>이전 측정점의 조건별 평균</summary>", "",
                "| 데이터 | KiB | 조회 수 | " + header, "|---|---:|---:|" + line]
        for d, c in paths:
            for h in stops[:-1]:
                out.append(f"| {NAMES[d]} | {c//1024} | {h:,} | " + comparison(data, [(d, c, h)], n))
        out += ["", "</details>"]
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", nargs="+", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    text = report(args.runs)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as f:
        f.write(text)
