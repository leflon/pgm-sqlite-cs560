"""Serial paired study of online switching, known horizon and fixed RBS."""
import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import time

from run_metadata_study import file_hash, require
from run_study import ROOT
from summarize_budget_study import DATASETS, HOLDOUT_DATA
from summarize_strategy_reuse import ENGINES


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=ENGINES, required=True)
    parser.add_argument("--build-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--rank-model", type=Path,
                        help="default: original v3 at 1M rows, size bundle at other sizes")
    parser.add_argument("--compare-rank", type=Path, help="additional online model on the same SQL paths")
    parser.add_argument("--rows", type=int, default=1_000_000)
    parser.add_argument("--budget-bytes", type=int, choices=[4096, 8192, 16384, 32768, 65536],
                        help="restrict the paired sweep to a single cap")
    parser.add_argument("--snapshot-dir", type=Path, help="directory from prepare_size_study.py")
    parser.add_argument("--datasets", choices=DATASETS, default="all")
    parser.add_argument("--repeats", type=int, default=4)
    parser.add_argument("--seed", type=int, default=97700)
    parser.add_argument("--batch-size", type=int, default=512)
    parser.add_argument("--horizons", default="1000,10000,100000,400000,1000000,2000000,4000000,8000000,12000000,16000000",
                        help="checkpoints rounded up to whole batches")
    args = parser.parse_args()
    if args.rank_model is None:
        folder = "rank-rbs" if args.rows == 1_000_000 else "rank-sizes"
        args.rank_model = ROOT / "models" / folder / "rank.tsv"
    batch = args.batch_size
    require(1 <= batch <= 65536 and args.repeats > 0 and args.seed >= 0, "invalid batch, repeats or seed")
    horizons = [((int(h) + batch - 1) // batch) * batch for h in args.horizons.split(",")]
    require(min(horizons) > 0 and sorted(set(horizons)) == horizons, "need strictly increasing batch checkpoints")
    exe = args.build_dir.resolve() / ("reuse_" + args.engine + (".exe" if os.name == "nt" else ""))
    root = args.output_dir.resolve()
    stage = root.with_name(root.name + ".partial")
    require(exe.is_file() and args.rank_model.is_file(), "executable or model missing")
    require(not root.exists() and not stage.exists(), f"choose a new output directory: {root}")
    env = os.environ.copy()
    data = DATASETS[args.datasets]
    if args.snapshot_dir:
        data = {name: str(args.snapshot_dir.resolve() / name) for name in data}
    require(args.rows > 0, "expected positive row count")
    for src in data.values():
        with (ROOT / src).open("rb") as f:
            count, = struct.unpack("<Q", f.read(8))
        require(count >= args.rows and count % args.rows == 0,
                f"snapshot size must evenly divide {count} ranks in {src}")
    manifest = dict(engine=args.engine, datasets=data, seed=args.seed, repeats=args.repeats,
                    horizons=horizons, batch_size=batch, rows=args.rows,
                    inputs={d: file_hash(ROOT / src) for d, src in data.items()},
                    model_sha256=file_hash(args.rank_model), exe_sha256=file_hash(exe),
                    cpu=platform.processor(), platform=platform.platform())
    if args.engine == "postgres":
        module = exe.with_name("pgm_reuse_backend" + (".dll" if os.name == "nt" else ".so"))
        env["PGM_POSTGRES_MODULE"] = str(module)
        manifest["module_sha256"] = file_hash(module)
        manifest["server"] = subprocess.check_output([exe, "--server-version"], env=env, text=True).strip()
    if args.compare_rank:
        manifest["reference_sha256"] = file_hash(args.compare_rank)
    if args.budget_bytes:
        manifest["caps"] = [args.budget_bytes]
    stage.mkdir(parents=True)
    if args.compare_rank:
        shutil.copyfile(args.compare_rank, stage / "reference.tsv")
        require(file_hash(stage / "reference.tsv") == manifest["reference_sha256"], "reference changed")
    model = stage / "rank.tsv"
    shutil.copyfile(args.rank_model, model)
    require(file_hash(model) == manifest["model_sha256"], "model changed before evaluation")
    (stage / "run.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    for name, src in data.items():
        out = stage / name
        cmd = [exe, "--source", src, "--rows", str(manifest["rows"]), "--rank-model", model,
               "--rank-online", "paired", "--seed", str(args.seed), "--repeats", str(args.repeats),
               "--batch-size", str(batch), "--horizons", ",".join(map(str, horizons)), "--output-dir", out]
        if name in HOLDOUT_DATA:
            cmd.extend(["--center-unsigned", "1"])
        if args.compare_rank:
            cmd.extend(["--compare-rank", stage / "reference.tsv"])
        if args.budget_bytes:
            cmd.extend(["--budget-bytes", str(args.budget_bytes)])
        start = time.monotonic()
        with out.with_suffix(".log").open("w", encoding="utf-8") as log:
            subprocess.run(cmd, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT, check=True)
        print(args.engine, name, f"{time.monotonic()-start:.1f}s", flush=True)
    stage.rename(root)


if __name__ == "__main__":
    main()
