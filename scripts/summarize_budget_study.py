"""Validate paired candidate paths and report the cost of the frozen choices."""
import argparse
import csv
import json
import math
from pathlib import Path
from statistics import mean, median

from prepare_sosd_holdout import SOURCES
from fit_rbs_cost import bits_for
from run_metadata_study import FEATURES, file_hash, load_frozen_model, predict, require
from run_paired_study import POINT_DATA
from summarize_strategy_reuse import ENGINES, read_csv, rows_by_key


BUDGETS = ("matched", "4KiB", "8KiB", "16KiB", "32KiB", "64KiB")
FIXED = ("binary", "pgm64", "sparse")
HOLDOUT_DATA = {name: f"data/{name}_1M_uint64" for name in SOURCES}
DATASETS = {"original": POINT_DATA, "holdout": HOLDOUT_DATA, "all": {**POINT_DATA, **HOLDOUT_DATA}}


def validate_datasets(manifest):
    datasets = manifest["datasets"]
    require(datasets in DATASETS.values(), "unknown dataset group")
    samples = manifest.get("sample_sha256", {})
    require(set(samples) == set(datasets).intersection(HOLDOUT_DATA), "missing or unexpected holdout samples")
    require(manifest.get("center_unsigned", []) == sorted(samples), "unexpected unsigned key mapping")
    for name, digest in samples.items():
        require(len(digest) == 64 and all(c in "0123456789abcdef" for c in digest),
                f"invalid sample hash for {name}")
    return samples


def controls(n, pgm_bytes):
    require(pgm_bytes >= 8, "PGM buffer too small for a sparse entry")
    for label in BUDGETS:
        cap = pgm_bytes if label == "matched" else int(label[:-3]) * 1024
        slots = cap // 8
        yield label, cap, f"sparse{(n + slots - 1) // slots}"


def read_trial(directory, manifest, model, name, rep):
    horizons = manifest["horizons"]
    source = manifest["datasets"][name]
    n, seed = manifest["rows"], manifest["seed"]
    stats = read_csv(directory / "key_stats.csv")
    require(len(stats) == 1, f"{directory}: invalid profile count")
    features = tuple(float(stats[0][k]) for k in FEATURES)
    require(all(math.isfinite(x) for x in features), f"{directory}: invalid features")
    raw = rows_by_key(directory / "candidates.csv", ("queries", "arm"))
    picks = rows_by_key(directory / "decisions.csv", ("queries",))
    pgm_bytes = int(raw[str(horizons[0]), "pgm64"]["index_bytes"])
    caps = list(controls(n, pgm_bytes))
    arms = {"binary", "pgm64", *(k for _, _, k in caps)}
    rbs_widths = set()
    if "rbs" in manifest.get("rank_fit", {}):
        rbs_widths = {bits_for(cap) for _, cap, _ in caps} - {0}
        arms.update(f"rbs{bits}" for bits in rbs_widths)
    require(len(raw) == len(arms) * len(horizons) and len(picks) == len(horizons),
            f"{directory}: missing or extra measurements")
    for r in (*raw.values(), *picks.values()):
        require(int(r["repeat"]) == rep and int(r["eval_seed"]) == seed + 2 * rep + 1,
                f"{directory}: unexpected repeat or evaluation seed")
    results, fingerprint = {}, {}
    paths, last_read = {}, dict.fromkeys(arms, 0)
    batch_size = manifest.get("batch_size", 1)
    require(isinstance(batch_size, int) and 1 <= batch_size <= 65536, "invalid batch size")
    last_h = statements = 0
    for h in horizons:
        statements += (h - last_h + batch_size - 1) // batch_size
        last_h = h
        profile, prediction = predict(model, features, h)
        pick = picks[str(h),]
        require((pick["profile"], pick["requested"]) == (profile, prediction) and int(pick["decision_ns"]) >= 0,
                f"{directory}: estimator output disagrees with frozen model")
        group = {arm: raw[str(h), arm] for arm in arms}
        require(len({r["checksum"] for r in group.values()}) == 1, f"{directory}: lookup mismatch")
        for arm, r in group.items():
            require(int(r.get("batch_size", 1)) == batch_size and
                    int(r.get("statements", h if batch_size == 1 else -1)) == statements,
                    f"{directory}: incorrect batch size or statement count for {arm}")
            size, slot, setup, read, total = (int(r[k]) for k in
                ("index_bytes", "run_order", "setup_ns", "read_ns", "total_ns"))
            require(r["dataset"] == source and int(r["n"]) == n and int(r["seed"]) == seed,
                    f"{directory}: input mismatch")
            require(paths.setdefault(arm, (size, slot, setup)) == (size, slot, setup)
                    and setup >= 0 and read >= last_read[arm] and setup + read == total > 0,
                    f"{directory}: inconsistent path cost for {arm}")
            last_read[arm] = read
            fingerprint[h, arm] = (features, size, slot, int(r["checksum"]))
        results[h] = pick, group
    require({path[1] for path in paths.values()} == set(range(len(arms))) and paths["binary"][0] == 0,
            f"{directory}: invalid order or binary allocation")
    for bits in rbs_widths:
        require(paths[f"rbs{bits}"][0] == 4 << bits, f"{directory}: invalid RBS allocation")
    for _, cap, sparse in caps:
        stride = int(sparse[6:])
        require(((n + stride - 1) // stride) * 8 <= paths[sparse][0] <= cap,
                f"{directory}: invalid sparse allocation for {sparse}")
    return results, fingerprint, sorted(paths, key=lambda a: paths[a][1])


def pct(time, reference):
    return 100 * (time / reference - 1)


def score_cell(engine, name, h, label, cap, sparse, trials):
    # A sparse choice uses the predeclared stride for this cap. The model was
    # fitted at stride 123. Other caps measure transfer without refitting.
    def ns(arm):
        return [int(g[arm]["total_ns"]) for _, g in trials]

    _, first = trials[0]
    pgm_bytes = int(first["pgm64"]["index_bytes"])
    eligible = pgm_bytes <= cap
    names = dict(binary="binary", pgm64="pgm64", sparse=sparse)
    bits = bits_for(cap)
    if bits and f"rbs{bits}" in first:
        names["rbs"] = f"rbs{bits}"
    fixed = {k: ns(v) for k, v in names.items() if k != "pgm64" or eligible}
    requested, = {p["requested"] for p, _ in trials}
    require(requested in names.values() or requested == "sparse123", "invalid strategy for cap")
    chosen = "sparse" if requested in ("sparse123", sparse) else requested
    if chosen == names.get("rbs"):
        chosen = "rbs"
    rejected = chosen not in fixed
    if rejected:
        # The previous metadata policy and archived rank sweeps used Binary.
        # New rank decisions record their alternative before any lookups.
        alternate, = {p.get("on_pgm_reject", "binary") for p, _ in trials}
        feasible = {arm: key for key, arm in names.items() if key != "pgm64" and key in fixed}
        require(alternate in feasible and int(first[alternate]["index_bytes"]) <= cap,
                "invalid fallback for cap")
        chosen = feasible[alternate]
    # Reuse exactly the same reads. An oversized PGM is discovered at setup.
    # Charge its measured setup too, without charging any of its lookups.
    fees = [int(p["decision_ns"]) for p, _ in trials]
    waste = [int(g["pgm64"]["setup_ns"]) if rejected else 0 for _, g in trials]
    policy = [t + fee + w for t, fee, w in zip(fixed[chosen], fees, waste)]
    times = {k: mean(v) for k, v in fixed.items()}
    oracle = min(times, key=times.get)
    best = times[oracle]
    total = mean(policy)
    # This secondary bound also allows every coarser measured stride that fits.
    # It is kept separate from the three designated strategies.
    feasible = {k: mean(ns(k)) for k in sorted(first) if int(first[k]["index_bytes"]) <= cap}
    best_any = min(feasible, key=feasible.get)
    row = dict(engine=engine, dataset=name, budget=label, cap_bytes=cap, queries=h, repeats=len(trials),
               pgm_bytes=pgm_bytes, pgm_eligible=int(eligible), sparse_stride=int(sparse[6:]),
               sparse_bytes=int(first[sparse]["index_bytes"]), requested=requested, chosen=chosen,
               fallback=int(rejected), decision_us=mean(fees)/1e3, rejected_setup_ms=mean(waste)/1e6,
               binary_ms=times["binary"]/1e6, pgm64_ms=times["pgm64"]/1e6 if eligible else "",
               sparse_ms=times["sparse"]/1e6, estimator_ms=total/1e6, oracle=oracle,
               oracle_ms=best/1e6, regret_ms=(total-best)/1e6, regret_pct=pct(total, best),
               optimal_choice=int(times[chosen] == best),
               paired_oracle_ms=mean(map(min, zip(*fixed.values())))/1e6,
               all_strides_oracle=best_any, all_strides_ms=feasible[best_any]/1e6,
               pgm_vs_sparse_pct=pct(times["pgm64"], times["sparse"]) if eligible else "",
               pgm_paired_median_pct=median(pct(p, s) for p, s in zip(fixed["pgm64"], fixed["sparse"]))
               if eligible else "",
               pgm_wins_vs_sparse=sum(p < s for p, s in zip(fixed["pgm64"], fixed["sparse"])) if eligible else "")
    if any(k.startswith("rbs") for k in first):
        row.update(rbs_bits=bits, rbs_bytes=int(first[names["rbs"]]["index_bytes"]) if bits else "",
                   rbs_ms=times["rbs"]/1e6 if bits else "")
    return row, {**fixed, "estimator": policy}


def aggregate(pairs):
    cells = [r for r, _ in pairs]
    first = cells[0]
    strategies = (*FIXED, "rbs") if "rbs_bits" in first else FIXED
    eligible = [a for a in strategies if all(a in times for _, times in pairs)]
    sums = {a: [sum(v) for v in zip(*(times[a] for _, times in pairs))] for a in (*eligible, "estimator")}
    totals = {a: mean(t)/1e6 for a, t in sums.items()}
    fixed = min(eligible, key=totals.get)
    estimator = totals["estimator"]
    oracle = sum(r["oracle_ms"] for r in cells)
    lower = sum(r["all_strides_ms"] for r in cells)
    return dict(engine=first["engine"], budget=first["budget"], conditions=len(cells),
                repeats=first["repeats"], **{a+"_ms": totals.get(a, "") for a in strategies},
                estimator_ms=estimator, best_fixed=fixed, best_fixed_ms=totals[fixed],
                vs_fixed_pct=pct(estimator, totals[fixed]),
                wins_vs_fixed=sum(e < f for e, f in zip(sums["estimator"], sums[fixed])),
                oracle_ms=oracle, regret_ms=estimator-oracle, regret_pct=pct(estimator, oracle),
                all_strides_ms=lower, all_strides_regret_pct=pct(estimator, lower),
                matched_choices=sum(r["optimal_choice"] for r in cells),
                fallbacks=sum(r["fallback"] for r in cells),
                mean_cell_regret_pct=mean(r["regret_pct"] for r in cells),
                worst_cell_regret_pct=max(r["regret_pct"] for r in cells))


def analyze(root):
    m = json.loads((root / "run.json").read_text(encoding="utf-8"))
    engine = m["engine"]
    samples = validate_datasets(m)
    require(engine in ENGINES and m["epsilon"] == 64
            and m["horizons"] == sorted(set(m["horizons"])) and min(m["repeats"], *m["horizons"]) > 0,
            f"{root}: invalid schedule")
    require(file_hash(root / "model.tsv") == m["model_sha256"], f"{root}: model hash mismatch")
    model = load_frozen_model(root / "model.tsv")
    pairs, shared = [], {}
    for name in m["datasets"]:
        data = []
        for rep in range(m["repeats"]):
            results, fingerprint, order = read_trial(root / name / str(rep), m, model, name, rep)
            if rep % 2:
                require(order == previous[::-1], f"{root}: candidate order did not reverse")
            previous = order
            if rep:
                require({k: v[:2] for k, v in fingerprint.items()} ==
                        {k: v[:2] for k, v in shared[name, 0].items()}, f"{root}: snapshot or allocation changed")
            shared[name, rep] = fingerprint
            data.append(results)
        size = int(data[0][m["horizons"][0]][1]["pgm64"]["index_bytes"])
        for label, cap, sparse in controls(m["rows"], size):
            for h in m["horizons"]:
                pairs.append(score_cell(engine, name, h, label, cap, sparse, [r[h] for r in data]))
    totals = [aggregate([(r, t) for r, t in pairs if r["budget"] == b]) for b in BUDGETS]
    return [r for r, _ in pairs], totals, (m["rows"], m["seed"], samples, shared, m.get("batch_size", 1))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--runs", type=Path, nargs="+", required=True)
    p.add_argument("--output-dir", type=Path, required=True)
    args = p.parse_args()
    cells, totals, seen = [], [], set()
    reference = None
    for root in args.runs:
        rows, summary, shared = analyze(root)
        engine = rows[0]["engine"]
        require(engine not in seen, f"repeated engine: {engine}")
        seen.add(engine)
        require(reference is None or shared == reference, f"{root}: inputs, order, footprints or checksums differ")
        reference = shared
        cells.extend(rows)
        totals.extend(summary)
    args.output_dir.mkdir(parents=True, exist_ok=False)
    for filename, rows in (("cells.csv", cells), ("summary.csv", totals)):
        with (args.output_dir / filename).open("x", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=rows[0])
            writer.writeheader()
            writer.writerows(rows)
        print(f"{filename}: {len(rows)} rows")


if __name__ == "__main__":
    main()
