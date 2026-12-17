"""Prepare nested SOSD samples or fit a bundle from synthetic rank_training files."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

from prepare_sosd_holdout import SOURCES, SOURCE_ROWS, sample
from run_metadata_study import file_hash, require
from run_paired_study import POINT_DATA
from run_study import ROOT


def snapshots(dest):
    try:
        from compression import zstd
    except ImportError:
        import zstandard as zstd
    hashes = {"facebook": "3b0f820caa0d62150e87ce94ec989978",
              "wikipedia": "4f1402b1c476d67f77d2da4955432f7d"}
    dest.mkdir(parents=True, exist_ok=True)
    for name in [*POINT_DATA, *SOURCES]:
        if name in POINT_DATA:
            src, count, md5 = (ROOT / POINT_DATA[name]).open("rb"), 200_000_000, hashes[name]
        else:
            src = zstd.open(ROOT / f"data/{name}_800M_uint64.zst", "rb")
            count, md5 = SOURCE_ROWS, SOURCES[name][1]
        with src:
            payload, info = sample(src, count, 4_000_000, md5)
        if name in POINT_DATA:
            require(not info["above_default_limit"], "unexpected unsigned keys")
            info["load_offset"] = 0
        (dest / name).write_bytes(payload)
        (dest / f"{name}.json").write_text(json.dumps(info, indent=2) + "\n", encoding="ascii")
        print(name, info["distinct"], info["sha256"], flush=True)


def fit(src, dest):
    models = {1_000_000: ROOT / "models/rank-rbs/rank.tsv"}
    for n in (100_000, 4_000_000):
        base = dest / f"base-{n}"
        for method, script, folder, flags in [
            ("base", "fit_rank_cost.py", base, []),
            ("rbs", "fit_rbs_cost.py", dest / f"fit-{n}", ["--base-dir", base]),
        ]:
            inputs = [src / f"{n}-{i}-{method}.csv" for i in (1, 2, 3)]
            subprocess.run([sys.executable, "-B", ROOT / "scripts" / script, *flags, "--training",
                            *inputs, "--output-dir", folder], check=True)
        models[n] = dest / f"fit-{n}/rank.tsv"
    for name, sizes in [("rank", sorted(models)), ("scaled", [1_000_000])]:
        with (dest / f"{name}.tsv").open("x", encoding="ascii", newline="\n") as f:
            f.write(f"rank-sizes-v1\t{len(sizes)}\n")
            for n in sizes:
                model = models[n].read_text(encoding="ascii")
                require(model.splitlines()[0].split()[:3] == ["rank-rbs-v3", str(n), "12"],
                        f"wrong calibration size or model type in {models[n]}")
                f.write(model.rstrip() + "\n")
        print(name, file_hash(dest / f"{name}.tsv"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--training-dir", type=Path, help="fit models instead of preparing 4M samples")
    args = parser.parse_args()
    if args.training_dir:
        fit(args.training_dir, args.output_dir)
    else:
        snapshots(args.output_dir)
