"""Compare key-statistics selection with pooled synthetic costs on the same held-out fixed arms."""
import argparse
from collections import Counter
import csv
from io import StringIO
import json
from pathlib import Path
from statistics import mean, median

from run_metadata_study import BUDGET, CANDIDATES, ROOT, Profile, file_hash, heldout_cells, load_frozen_model, require


def summarize(engine, scope, dataset, horizon, cells, pooled):
    reps = sorted(cells[0][1])
    sums = {name: [0] * len(reps) for name in ("profile", "blind", *CANDIDATES)}
    counts = {name: Counter() for name in ("profile", "blind")}
    disagreements = 0
    for h, by_rep in cells:
        # The pooled policy sees only the engine and the known number of lookups.
        scores = pooled.scores(h)
        pick = min(range(len(CANDIDATES)), key=scores.__getitem__)
        requested = CANDIDATES[pick]
        for i, rep in enumerate(reps):
            observed, arms = by_rep[rep]
            blind = requested if int(arms[requested]["index_bytes"]) <= BUDGET else "binary"
            profile = observed["chosen"]
            disagreements += profile != blind
            for policy, candidate in (("profile", profile), ("blind", blind)):
                sums[policy][i] += int(arms[candidate]["total_ns"])
                counts[policy][candidate] += 1
            for c in CANDIDATES:
                sums[c][i] += int(arms[c]["total_ns"])
    eligible = [c for c in CANDIDATES if all(int(arms[c]["index_bytes"]) <= BUDGET
                for _, case in cells for _, arms in case.values())]
    best = min(eligible, key=lambda c: mean(sums[c]))
    nearest, blind = sums["profile"], sums["blind"]
    return dict(engine=engine, scope=scope, dataset=dataset, queries=horizon,
                deployments=len(cells), repeats=len(reps), best_fixed=best, best_fixed_ms=mean(sums[best]) / 1e6,
                profile_path_ms=mean(nearest) / 1e6, pooled_path_ms=mean(blind) / 1e6,
                profile_minus_pooled_ms=(mean(nearest) - mean(blind)) / 1e6,
                profile_slower_pct=100 * (mean(nearest) / mean(blind) - 1),
                profile_beats_pooled=sum(a < b for a, b in zip(nearest, blind)),
                profile_ties_pooled=sum(a == b for a, b in zip(nearest, blind)),
                different_choices=disagreements,
                **{f"{policy}_{c}": votes[c] for policy, votes in counts.items() for c in CANDIDATES})


def ablation(root):
    manifest = json.loads((root / "run.json").read_text(encoding="utf-8"))
    engine = manifest["engine"]
    model = root / "model.tsv"
    require(file_hash(model) == manifest["model_sha256"], "published cost model changed")
    profiles = load_frozen_model(model)
    all_rows = tuple(row for profile in profiles.values() for row in profile.repeats)
    if len(all_rows) == len(profiles):
        # Preserve the original ablation for headerless absolute-cost models.
        all_rows = (tuple(median(values) for values in zip(*all_rows)),)
    pooled = Profile((), all_rows)
    horizons = manifest["horizons"]
    cases = {}
    for dataset, source in manifest["datasets"].items():
        base = ROOT / manifest["base_root"] / dataset / engine
        cases[dataset] = heldout_cells(root / dataset / engine, base, profiles, source, manifest["rows"],
                                       manifest["repeats"], horizons, manifest.get("control_name"),
                                       manifest["eval_seed"])
    result = [summarize(engine, "case", dataset, h, [(h, data[h])], pooled)
              for dataset, data in cases.items() for h in horizons]
    for h in horizons:
        result.append(summarize(engine, "horizon", "all", h, [(h, data[h]) for data in cases.values()], pooled))
    result.append(summarize(engine, "portfolio", "all", "all",
                            [(h, data[h]) for data in cases.values() for h in horizons], pooled))
    target = root / "ablation.csv"
    text = StringIO(newline="")
    writer = csv.DictWriter(text, fieldnames=result[0], lineterminator="\n")
    writer.writeheader()
    writer.writerows(result)
    content = text.getvalue()
    if target.exists():
        require(target.read_text(encoding="utf-8") == content, f"refusing to change existing output {target}")
    else:
        with target.open("x", encoding="utf-8", newline="") as out:
            out.write(content)
    print(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "The pooled rule uses paired observations from all four synthetic profiles. Legacy models pool "
        "absolute cost coefficients. Reported times are construction and reads of the chosen fixed arm; both selectors' "
        "decision times, training, and any failed over-budget builds are excluded."))
    parser.add_argument("results_root", type=Path, nargs="+")
    for directory in parser.parse_args().results_root:
        ablation(directory)
