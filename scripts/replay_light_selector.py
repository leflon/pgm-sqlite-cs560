"""Replay two probe budgets and a cross-dataset lookup rule on identical measured fixed arms."""
import argparse
from collections import Counter
from pathlib import Path
from statistics import mean
from summarize_strategy_reuse import CANDIDATES, check, load_run, rows_by_key, write_summary


def predicted_choice(probes, repeat, horizon):
    def cost(candidate):
        p = probes[str(repeat), candidate]
        return int(p["setup_ns"]) * int(p["cal_queries"]) + int(p["read_ns"]) * horizon
    return min(CANDIDATES, key=cost)


def verify_pair(original, light, location):
    cells, probes = original
    short_cells, short_probes = light
    check(set(short_cells) <= set(cells) and probes.keys() == short_probes.keys(),
          location, "incompatible horizons or repetitions")
    fields = ("dataset", "n", "seed", "cal_seed", "cal_order", "index_bytes")
    for k, p in probes.items():
        check(all(p[f] == short_probes[k][f] for f in fields), location, "different probe inputs")
    for h, by_repeat in short_cells.items():
        for rep, group in by_repeat.items():
            for c in CANDIDATES:
                fields = ("dataset", "n", "seed", "eval_seed", "checksum", "index_bytes", "run_order")
                check(all(group[c][f] == cells[h][rep][c][f] for f in fields),
                      location, "fixed workloads differ")


def summarize(engine, horizon, trials, policies):
    repeats = sorted({t["repeat"] for t in trials})
    def totals(values):
        return [sum(value for t, value in zip(trials, values) if t["repeat"] == rep) for rep in repeats]
    fixed = {s: totals([int(t["fixed"][s]["total_ns"]) for t in trials]) for s in CANDIDATES}
    best = min(CANDIDATES, key=lambda s: mean(fixed[s]))
    baseline = mean(fixed[best])
    for name in policies:
        entries = [t[name] for t in trials]
        calibration = [p[1] for p in entries]
        decision = [p[2] or 0 for p in entries]
        chosen = [int(t["fixed"][p[0]]["total_ns"]) for t, p in zip(trials, entries)]
        measured = totals([c + s + d for c, s, d in zip(chosen, calibration, decision)])
        counts = Counter(p[0] for p in entries)
        yield dict(engine=engine, horizon=horizon, deployments=len(trials) // len(repeats),
                   repeats=len(repeats), policy=name, best_fixed=best, best_fixed_ms=baseline / 1e6,
                   chosen_fixed_arms_ms=mean(totals(chosen)) / 1e6,
                   calibration_ms=mean(totals(calibration)) / 1e6,
                   decision_ms_counted=mean(totals(decision)) / 1e6,
                   decisions_unmeasured=sum(p[2] is None for p in entries),
                   replay_total_ms=mean(measured) / 1e6, slower_pct=100 * (mean(measured) / baseline - 1),
                   paired_wins=sum(t < b for t, b in zip(measured, fixed[best])),
                   **{"chose_" + s: counts[s] for s in CANDIDATES})


def replay_rows(base, light):
    check(base.root.resolve() != light.root.resolve(), light.root, "specify distinct result directories")
    for f in ("platform", "cpu", "sha256", "datasets", "modules_sha256", "server_versions"):
        check(base.manifest.get(f) == light.manifest.get(f), light.root, f"manifest differs at {f}")
    for f in set(base.options) | set(light.options):
        if f not in {"--calibration-queries", "--horizons"}:
            check(base.options.get(f) == light.options.get(f), light.root, f"manifest differs at {f}")
    counts = [int(o.options["--calibration-queries"]) for o in (base, light)]
    check(counts[0] > counts[1], light.root, "expected smaller second probe budget")
    datasets = list(base.manifest["datasets"])
    check(len(datasets) == 2, base.root, "cross-dataset rule needs exactly two datasets")
    policies = ["other_dataset", *[f"probe_{n}" for n in counts]]
    output = []
    for engine in base.cells:
        trials = []
        for dataset, other in zip(datasets, reversed(datasets)):
            paired = []
            for run in (base, light):
                folder = run.root / dataset / engine
                check(run.eligible[engine, dataset] == set(CANDIDATES), folder, "expected all candidates to fit")
                probes = rows_by_key(folder / "calibration.csv", ("repeat", "candidate"))
                paired.append((run.cells[engine][dataset], probes))
            primary, small = paired
            verify_pair(primary, small, (engine, dataset))
            for h, by_repeat in primary[0].items():
                training = base.cells[engine][other][h]
                # Fit solely on fixed arms from the other dataset at the same planned lookup count.
                transferred = min(CANDIDATES, key=lambda s: sum(int(g[s]["total_ns"]) for g in training.values()))
                for rep, group in by_repeat.items():
                    trial = dict(horizon=h, repeat=rep, fixed=group, other_dataset=(transferred, 0, None))
                    for policy, (cells, probes) in zip(policies[1:], (primary, small)):
                        strategy = predicted_choice(probes, rep, h)
                        decision = None
                        if h in cells:
                            observed = cells[h][rep]["selector"]
                            check(strategy == observed["chosen"], (dataset, engine, h, rep), "choice mismatch")
                            decision = int(observed["selection_ns"])
                        calibration = int(probes[str(rep), strategy]["calibration_ns"])
                        trial[policy] = strategy, calibration, decision
                    trials.append(trial)
        for h in sorted({t["horizon"] for t in trials}):
            output.extend(summarize(engine, h, [t for t in trials if t["horizon"] == h], policies))
        output.extend(summarize(engine, "all", trials, policies))
    return output


def replay(base_root, light_root):
    path = light_root / "light_selector_replay.csv"
    write_summary(path, replay_rows(load_run(base_root), load_run(light_root)))
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "All policies use the original run's measured fixed arms. The cross-dataset rule pays no simulated "
        "lookup cost. Probe policies pay measured calibration and, where available, measured decision time. "
        "decisions_unmeasured counts omitted decision timings across repeats. A portfolio sums all horizon "
        "deployments per repeat, then averages the repeats. Positive slower_pct means longer than best fixed."))
    parser.add_argument("base_root", type=Path)
    parser.add_argument("light_root", type=Path)
    print(replay(**vars(parser.parse_args())))
