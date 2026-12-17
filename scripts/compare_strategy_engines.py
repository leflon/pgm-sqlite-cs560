"""Compare separately measured engines after verifying identical point-lookup workloads."""
import argparse
from pathlib import Path

from replay_light_selector import replay_rows
from summarize_strategy_reuse import check, load_run, summary_rows, write_summary


def compare(pairs, output):
    stage = output.with_name(output.name + ".partial")
    check(not output.exists() and not stage.exists(), output, "choose a fresh output directory")
    base_rows, light_rows, replay = [], [], []
    reference = None
    engines = set()
    for base_path, light_path in pairs:
        runs = (load_run(base_path), load_run(light_path))
        base, light = runs
        check(not engines.intersection(base.cells), base_path, "duplicate engine in run pairs")
        engines.update(base.cells)
        if reference is not None:
            for run, first in zip(runs, reference):
                check(run.options == first.options, run.root, "lookup schedules or probe counts differ")
                for field in ("cpu", "platform", "datasets"):
                    check(run.manifest[field] == first.manifest[field], run.root, f"different {field}")
                check(run.inputs == first.inputs, run.root,
                      "engines disagree on workload checksums, seeds, sizes or fixed order")
        else:
            reference = runs
        base_rows.extend(summary_rows(base))
        light_rows.extend(summary_rows(light))
        replay.extend(replay_rows(base, light))
    for row in replay:
        # A negative budget means even free selection of these arms is slower than the best fixed policy.
        free_saving = row["best_fixed_ms"] - row["chosen_fixed_arms_ms"]
        row["free_choice_saving_ms"] = free_saving
        row["break_even_selection_ms_per_deployment"] = free_saving / row["deployments"]
    stage.mkdir(parents=True)
    write_summary(stage / "full_live.csv", base_rows)
    write_summary(stage / "light_live.csv", light_rows)
    write_summary(stage / "matched_replay.csv", replay)
    stage.rename(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", nargs=2, required=True, action="append", type=Path,
                        metavar=("FULL", "LIGHT"), help="pair of result roots, repeat for other engines")
    parser.add_argument("--output", required=True, type=Path, help="fresh comparison directory")
    args = parser.parse_args()
    compare(args.runs, args.output)
    print(f"Verified engine workloads and wrote comparisons to {args.output}")
