"""Extend a frozen rank-v1 model using paired synthetic RBS vs binary measurements."""
import argparse
import csv
import json
import math
from pathlib import Path
from statistics import median

from fit_rank_cost import FEATURES, arms_for, calibration_rows, fit, paired_rounds, strides_for
from run_metadata_study import file_hash, require
from summarize_strategy_reuse import read_csv

BITS = tuple(range(9, 15))
COLLISIONS = ("collision_1", "collision_4", "collision_16")
ARMS = ("binary", *(f"rbs{b}" for b in BITS))
PROFILES = 96


def bits_for(cap):
    bits = min(BITS[-1], (cap // 4).bit_length() - 1)
    return bits if bits >= BITS[0] else 0


def calibrate(files, fast_quartile=True):
    rounds = [[] for _ in range(PROFILES)]
    features = {}
    hashes = [file_hash(path) for path in files]
    require(len(set(hashes)) == len(hashes), "duplicate RBS training file")
    for path in files:
        rows = read_csv(path)
        data = {(int(r["profile"]), int(r["repeat"]), r["arm"]): r for r in rows}
        require(len(data) == len(rows) == PROFILES * len(ARMS)**2, "incomplete RBS training")
        for i in range(PROFILES):
            slots = {arm: set() for arm in ARMS}
            for rep in range(len(ARMS)):
                ref = data[i, rep, "binary"]
                require(int(ref["seed"]) == 713300 + rep and int(ref["queries"]) == 65536 and
                        int(ref["index_bytes"]) == 0, "invalid binary reference")
                slots["binary"].add(int(ref["slot"]))
                labels = {}
                read_sum = int(ref["read_ns"])
                for b in BITS:
                    r = data[i, rep, f"rbs{b}"]
                    require(all(r[k] == ref[k] for k in ("seed", "queries", "checksum")) and
                            int(r["index_bytes"]) == 4 << b, "unpaired RBS trial")
                    slots[r["arm"]].add(int(r["slot"]))
                    x = tuple(float(r[k]) for k in COLLISIONS)
                    require(all(0 <= v <= 1 for v in x) and features.setdefault((b, i), x) == x,
                            "inconsistent prefix samples")
                    read_sum += int(r["read_ns"])
                    labels[b] = (int(r["setup_ns"]) - int(ref["setup_ns"]),
                                 (int(r["read_ns"]) - int(ref["read_ns"])) / int(ref["queries"]))
                rounds[i].append((read_sum, labels))
            require(all(s == set(range(len(ARMS))) for s in slots.values()), "unbalanced RBS slots")
    kept = [paired_rounds(profile, fast_quartile) for profile in rounds]
    stats = dict(training_sha256=hashes, features=COLLISIONS, profiles=PROFILES,
                 fast_quartile=fast_quartile, retained=len(kept[0]),
                 repeats=len(files)*len(ARMS), layout="implicit_end", bits=BITS)
    extra = []
    for b in BITS:
        samples = [(features[b, i], [median(col) for col in zip(*(trial[b] for trial in kept[i]))])
                   for i in range(PROFILES)]
        weights, report = fit(samples, len(COLLISIONS), size_target=False)
        report.pop("size_log_offset")
        stats[str(b)] = report
        for suffix, row in zip(("setup", "seek"), weights):
            extra.append([f"rbs{b}_{suffix}", *row])
        extra.append([f"rbs{b}_mae", *report["mae_ns"]])
    return stats, extra


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-dir", type=Path, required=True)
    parser.add_argument("--training", type=Path, nargs="+", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    base, dest = args.base_dir, args.output_dir
    info = json.loads((base / "fit.json").read_text(encoding="utf8"))
    n = calibration_rows(args.training)
    base_arms = arms_for(n)
    require("rbs" not in info and info["rows"] == n and info["epsilon"] == 64 and
            tuple(info["features"]) == FEATURES, "expected a rank-v1 base fit at the RBS training size")
    for key in ("rank", "basic"):
        require(file_hash(base / f"{key}.tsv") == info[key]["sha256"], f"changed {key} model")
    lines = (base / "rank.tsv").read_text(encoding="ascii").splitlines()
    require(lines[0].split()[:3] == ["rank-v1", str(n), "12"], "unexpected rank header")
    if n != 1_000_000:
        require(lines[1].split() == ["strides", *map(str, strides_for(n))], "wrong sparse strides")
    errors = info["rank"].get("mae_ns", [])
    require(len(errors) == 2*(len(base_arms)-1) and all(math.isfinite(x) and x >= 0 for x in errors),
            "base model needs per-target MAEs. Refit with fit_rank_cost.py")
    base_errors = [[f"{arm}_mae", *errors[2*i:2*i+2]] for i, arm in enumerate(base_arms[1:])]
    info["rbs"], extra = calibrate(args.training, info["fast_quartile"])
    info["rbs"]["base_sha256"] = info["rank"]["sha256"]
    dest.mkdir(parents=True, exist_ok=False)
    (dest / "basic.tsv").write_bytes((base / "basic.tsv").read_bytes())
    with (dest / "rank.tsv").open("x", encoding="ascii", newline="") as f:
        f.write(("\n".join(lines) + "\n").replace("rank-v1", "rank-rbs-v3", 1))
        csv.writer(f, delimiter="\t", lineterminator="\n").writerows(base_errors + extra)
    info["rank"]["sha256"] = file_hash(dest / "rank.tsv")
    (dest / "fit.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
