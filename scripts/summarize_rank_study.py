"""Verify native rank choices and compare policies on shared SQL trajectories."""
import argparse
import csv
import json
import math
from pathlib import Path
from statistics import mean

from fit_rank_cost import ARMS as BASE_ARMS, FEATURES, STRIDES, TARGETS, evaluate
from fit_rbs_cost import BITS, COLLISIONS, bits_for
from run_metadata_study import file_hash, load_frozen_model, require
from summarize_budget_study import BUDGETS, aggregate, controls, pct, read_trial, score_cell, validate_datasets
from summarize_strategy_reuse import ENGINES, read_csv, rows_by_key


def models(root, fit):
    require(fit["rows"] == 1_000_000 and fit["epsilon"] == 64 and tuple(fit["features"]) == FEATURES,
            f"{root}: incompatible regression model")
    result = {}
    for key, size in (("rank", len(FEATURES)), ("basic", 3)):
        path = root / (key + ".tsv")
        require(file_hash(path) == fit[key]["sha256"], f"{path}: changed model")
        header, *lines = [r.split() for r in path.read_text(encoding="ascii").splitlines()]
        rbs = {}
        margins = {}
        extended = key == "rank" and "rbs" in fit
        version = "rank-v1"
        if extended:
            meta = fit["rbs"]
            require(tuple(meta["bits"]) == BITS and tuple(meta["features"]) == COLLISIONS
                    and meta["layout"] == "implicit_end", "unexpected RBS model layout")
            lines, extra = lines[:len(TARGETS)], lines[len(TARGETS):]
            guarded = "mae_ns" in meta[str(BITS[0])]
            version = "rank-rbs-v2" if guarded else "rank-rbs-v1"
            if "mae_ns" in fit[key]:
                version = "rank-rbs-v3"
                require(guarded and meta["fast_quartile"] == fit["fast_quartile"],
                        "inconsistent rank training filters")
                for block in (fit, meta):
                    count = block["repeats"] // 4 if block["fast_quartile"] else block["repeats"]
                    require(block["retained"] == count > 0, "inconsistent training round count")
                arms = BASE_ARMS[1:]
                base, extra = extra[:len(arms)], extra[len(arms):]
                require([r[0] for r in base] == [f"{arm}_mae" for arm in arms]
                        and all(len(r) == 3 for r in base), "invalid base MAE rows")
                errors = [float(x) for r in base for x in r[1:]]
                require(errors == fit[key]["mae_ns"] and all(math.isfinite(x) and x >= 0 for x in errors),
                        "invalid base margins")
                for i, arm in enumerate(arms):
                    margins[arm] = errors[2*i:2*i+2]
            targets = ("setup", "seek", "mae") if guarded else ("setup", "seek")
            require([r[0] for r in extra] == [f"rbs{b}_{k}" for b in BITS for k in targets]
                    and all(len(r) == (3 if r[0].endswith("_mae") else 2 + len(COLLISIONS))
                            for r in extra), "invalid RBS targets")
            for i, b in enumerate(BITS):
                start = len(targets) * i
                rbs[b] = [list(map(float, t[1:])) for t in extra[start:start+2]]
                require(all(math.isfinite(x) for row in rbs[b] for x in row), "invalid RBS weights")
                if guarded:
                    errors = list(map(float, extra[start+2][1:]))
                    require(errors == meta[str(b)]["mae_ns"] and
                            all(math.isfinite(x) and x >= 0 for x in errors), "invalid RBS margin")
                    margins[f"rbs{b}"] = errors
        require(header[:3] == [version, "1000000", str(size)] and
                [r[0] for r in lines] == TARGETS and all(len(r) == size + 2 for r in lines),
                f"{path}: unexpected model dimensions")
        weights = [list(map(float, r[1:])) for r in lines]
        offset = float(header[3])
        require(offset == fit[key]["size_log_offset"] and offset <= 0 and
                all(math.isfinite(z) for w in weights for z in w), f"{path}: invalid coefficients")
        result[key] = ((weights, offset), rbs, margins)
        if margins:
            result["rank_raw"] = ((weights, offset), rbs, {})
        if extended:
            result["rank_base"] = ((weights, offset), {}, {})
    return result


def interpolate_sparse(costs, sparse):
    stride = int(sparse[6:])
    lo = max((s for s in STRIDES if s <= stride), default=STRIDES[0])
    hi = min((s for s in STRIDES if s >= stride), default=STRIDES[-1])
    t = math.log(stride / lo) / math.log(hi / lo) if hi != lo else 0
    return (1-t)*costs[lo] + t*costs[hi]


def predict(model, features, h, cap, sparse, margins=None):
    weights, offset = model
    values = evaluate(weights, features)
    size = math.exp(values[-1] + offset)
    pgm = values[0] + h*values[1]
    costs = {s: values[j] + h*values[j+1] for s, j in zip(STRIDES, range(2, len(values)-1, 2))}
    cost = interpolate_sparse(costs, sparse)
    if margins and "pgm64" in margins:
        pgm += margins["pgm64"][0] + h*margins["pgm64"][1]
        cost += interpolate_sparse({s: margins[f"sparse{s}"][0] + h*margins[f"sparse{s}"][1]
                                    for s in STRIDES}, sparse)
    winner = sparse if cost < 0 else "binary"
    if size <= cap and pgm < min(cost, 0):
        winner = "pgm64"
    return winner, pgm, cost, size


def analyze(root, replay=None):
    m = json.loads((root/"run.json").read_text(encoding="utf-8"))
    engine = m["engine"]
    samples = validate_datasets(m)
    require(engine in ENGINES and m["rows"] == 1_000_000
            and m["epsilon"] == 64 and m["horizons"] == sorted(set(m["horizons"]))
            and min(m["repeats"], *m["horizons"]) > 0, f"{root}: bad inputs")
    require(file_hash(root/"model.tsv") == m["model_sha256"], "changed previous model")
    previous = load_frozen_model(root/"model.tsv")
    # Historical sweeps always paid for Binary after an oversized PGM.
    fallback = m.get("rank_fallback", "binary")
    require(fallback in ("binary", "next"), f"{root}: unknown rank fallback")
    fits = [(root, m["rank_fit"])]
    if replay:
        fits.append((replay, json.loads((replay/"fit.json").read_text(encoding="utf-8"))))
    variants = {}
    for i, (path, fit) in enumerate(fits):
        suffix = "fast" if fit.get("fast_quartile") else "all"
        require(("rbs" in fit) == ("rbs" in m["rank_fit"]), "replay requires the same candidate set")
        native_models = models(path, fit)
        if i == 0:
            policy_count = len(native_models)
        for key, (model, rbs, margins) in native_models.items():
            policy = f"{key}_{suffix}"
            require(policy not in variants, "replay requires a different training filter")
            variants[policy] = (key, model, rbs, margins, i == 0)
    policies = ["previous", *variants]
    pairs = []
    shared = {}
    for name in m["datasets"]:
        trials = []
        for rep in range(m["repeats"]):
            folder = root / name / str(rep)
            raw, fingerprint, order = read_trial(folder, m, previous, name, rep)
            if rep % 2:
                require(order == last_order[::-1], f"{folder}: arm order did not reverse")
            last_order = order
            stats = read_csv(folder/"rank_features.csv")
            require(len(stats) == 1, "missing rank features")
            features = tuple(float(stats[0][k]) for k in FEATURES)
            require(all(math.isfinite(v) and v >= 0 for v in features) and
                    features[:3] == next(iter(fingerprint.values()))[0], f"{folder}: invalid features")
            if rep:
                require(features == trials[0][2] and {k: t[1] for k, t in fingerprint.items()} == first_sizes,
                        f"{folder}: snapshot changed")
            else:
                first_sizes = {k: t[1] for k, t in fingerprint.items()}
            shared[name, rep] = fingerprint, features
            decisions = rows_by_key(folder/"rank.csv", ("policy", "queries", "cap_bytes"))
            require(len(decisions) == policy_count*len(BUDGETS)*len(m["horizons"]), f"{folder}: incomplete rank table")
            require(("on_pgm_reject" in next(iter(decisions.values()))) == (fallback == "next"),
                    f"{folder}: rank fallback disagrees with manifest")
            trials.append((raw, decisions, features))
        h0 = m["horizons"][0]
        size = first_sizes[h0, "pgm64"]
        for label, cap, sparse in controls(m["rows"], size):
            for h in m["horizons"]:
                prior = [(data[h][0], data[h][1]) for data, _, _ in trials]
                for policy in policies:
                    sample = prior
                    native, gap = True, ""
                    if policy != "previous":
                        key, model, rbs, margins, native = variants[policy]
                        sample = []
                        for rep, (data, decisions, features) in enumerate(trials):
                            record = decisions[key, str(h), str(cap)]
                            winner, pgm, cost, limit = predict(model, features, h, cap, sparse, margins)
                            alternate = sparse if cost < 0 else "binary"
                            if rbs:
                                bits = bits_for(cap)
                                collision = tuple(float(record[k]) for k in COLLISIONS)
                                require(int(record["rbs_bits"]) == bits and all(0 <= x <= 1 for x in collision),
                                        f"{root}: invalid RBS features")
                                if bits:
                                    setup, seek = evaluate(rbs[bits], collision)
                                    delta = setup + h * seek
                                    setup_mae, seek_mae = margins.get(f"rbs{bits}", (0., 0.))
                                    margin = setup_mae + h*seek_mae
                                    if native:
                                        require(math.isclose(float(record["rbs_delta_ns"]), delta,
                                                             rel_tol=1e-9, abs_tol=1e-4) and
                                                math.isclose(float(record.get("rbs_margin_ns", 0)), margin,
                                                             rel_tol=1e-9, abs_tol=1e-4), "RBS cost mismatch")
                                    if delta + margin < min(0, cost, pgm if limit <= cap else math.inf):
                                        winner = f"rbs{bits}"
                                    if delta + margin < min(0, cost):
                                        alternate = f"rbs{bits}"
                            if fallback == "binary":
                                alternate = "binary"
                            if native:
                                _, raw_pgm, raw_cost, _ = predict(model, features, h, cap, sparse)
                                if "pgm64" in margins or "pgm_margin_ns" in record:
                                    require(all(math.isclose(float(record[k]), v, rel_tol=1e-9, abs_tol=1e-4)
                                                for k, v in (("pgm_margin_ns", pgm - raw_pgm),
                                                             ("sparse_margin_ns", cost - raw_cost))),
                                            f"{root}: base margin mismatch")
                                require(int(record["repeat"]) == rep and record["eval_seed"] == data[h][0]["eval_seed"]
                                        and int(record["decision_ns"]) >= 0 and record["stride"] == sparse[6:]
                                        and record["requested"] == winner and
                                        record.get("on_pgm_reject", "binary") == alternate and
                                        all(math.isclose(float(record[k]), v, rel_tol=1e-9, abs_tol=1e-4)
                                            for k, v in (("pgm_delta_ns", raw_pgm), ("sparse_delta_ns", raw_cost),
                                                         ("size_estimate", limit))), f"{root}: decision mismatch")
                            # A replay changes only the coefficients. Use the matching native
                            # feature set's measured selection time and label the row explicitly.
                            sample.append((dict(record, requested=winner, on_pgm_reject=alternate), data[h][1]))
                            gap = (pgm-cost)/1e6
                    row, times = score_cell(engine, name, h, label, cap, sparse, sample)
                    if "rbs" in m["rank_fit"]:
                        ref = trials[0][1]["rank", str(h), str(cap)]
                        row.update({k: ref[k] for k in COLLISIONS})
                    row.update(policy=policy, mode="native" if native else "replay", predicted_pgm_minus_sparse_ms=gap)
                    pairs.append((row, times))
    totals = []
    for label in BUDGETS:
        for policy in policies:
            subset = [(r, t) for r, t in pairs if r["budget"] == label and r["policy"] == policy]
            summary = aggregate(subset)
            est = [sum(t) for t in zip(*(times["estimator"] for _, times in subset))]
            if policy == "previous":
                control = est
            summary.update(policy=policy, mode=subset[0][0]["mode"], vs_previous_pct=pct(mean(est), mean(control)),
                           wins_vs_previous=sum(a < b for a, b in zip(est, control)),
                           mean_decision_us=mean(row["decision_us"] for row, _ in subset))
            totals.append(summary)
    return [r for r, _ in pairs], totals, (m["seed"], m["jobs"], samples, shared, (fallback, [fit for _, fit in fits]),
                                          m.get("batch_size", 1))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--runs", required=True, nargs="+", type=Path)
    p.add_argument("--replay-dir", type=Path, help="also score a second frozen fit on these same observations")
    p.add_argument("--output-dir", type=Path, required=True)
    args = p.parse_args()
    cells, totals, seen = [], [], set()
    common = None
    for root in args.runs:
        rows, summary, shared = analyze(root, args.replay_dir)
        engine = rows[0]["engine"]
        require(engine not in seen and (common is None or shared == common),
                f"{root}: repeated engine or mismatched models, inputs, order, sizes or checksums")
        common = shared
        seen.add(engine)
        cells.extend(rows)
        totals.extend(summary)
    args.output_dir.mkdir(parents=True, exist_ok=False)
    for name, rows in (("cells", cells), ("summary", totals)):
        with (args.output_dir/(name+".csv")).open("x", encoding="utf-8", newline="") as output:
            writer = csv.DictWriter(output, fieldnames=rows[0])
            writer.writeheader()
            writer.writerows(rows)
        print(f"{name}: {len(rows)} rows")


if __name__ == "__main__":
    main()
