"""Run all physical candidates once per repeat, with a frozen estimator."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import time

from compare_metadata_models import load_model
from run_metadata_study import file_hash, require
from prepare_sosd_holdout import CENTER, SOURCES, SOURCE_ROWS
from run_study import ROOT
from summarize_budget_study import DATASETS, HOLDOUT_DATA, validate_datasets
from summarize_strategy_reuse import ENGINES


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--engine", required=True, choices=ENGINES)
    p.add_argument("--datasets", choices=DATASETS, default="original",
                   help="original: Facebook and Wikipedia, holdout: Books and OSM CellIDs, all: both sets")
    p.add_argument("--build-dir", type=Path, required=True)
    p.add_argument("--model-dir", type=Path, required=True)
    p.add_argument("--rank-dir", type=Path, help="also score the frozen rank and basic ridge models")
    p.add_argument("--output-dir", type=Path, required=True)
    p.add_argument("--seed", type=int, default=86000)
    p.add_argument("--repeats", type=int, default=6)
    p.add_argument("--jobs", type=int, default=1, help="independent single-threaded benchmark processes")
    p.add_argument("--batch-size", type=int, default=1, help="lookup keys per prepared SQL execution (1 keeps the scalar path)")
    p.add_argument("--horizons", default="1000,10000,100000,400000,1000000")
    args = p.parse_args()
    require(1 <= args.batch_size <= 65536, "batch size must be 1..65536")
    horizons = list(map(int, args.horizons.split(",")))
    require(min(*horizons, args.jobs, args.repeats) > 0 and args.seed >= 0 and
            horizons == sorted(set(horizons)), "invalid horizon schedule, seed or repeat count")
    model_dir = args.model_dir.resolve()
    rows = 1_000_000
    datasets = DATASETS[args.datasets]
    hashes = {}
    for name, path in datasets.items():
        if name in HOLDOUT_DATA:
            source = ROOT / path
            info = json.loads(source.with_suffix(".json").read_text(encoding="utf-8"))
            hashes[name] = file_hash(source)
            require(info["source_md5"] == SOURCES[name][1] and info["source_rows"] == SOURCE_ROWS
                    and info["stride"] == SOURCE_ROWS // rows and info["rows"] == rows
                    and info["load_offset"] == CENTER and info["sha256"] == hashes[name],
                    f"{name}: rerun prepare_sosd_holdout.py")
    training, _ = load_model(model_dir, args.engine, rows)
    train = {training["train_seed"] + 2*r for r in range(training.get("training_repeats", training["repeats"]))}
    require(train.isdisjoint(args.seed + 2*r + 1 for r in range(args.repeats)), "overlapping evaluation seeds")
    root = args.output_dir.resolve()
    stage = root.with_name(root.name + ".partial")
    require(not (root.exists() or stage.exists()), f"choose a new output directory: {root}")
    binary = "reuse_" + args.engine + (".exe" if os.name == "nt" else "")
    exe = next((d / binary for d in (args.build_dir, args.build_dir / "Release") if (d / binary).is_file()), None)
    require(exe is not None, f"missing {binary}")
    exe = exe.resolve()
    env = os.environ.copy()
    manifest = dict(engine=args.engine, rows=rows, seed=args.seed, repeats=args.repeats, jobs=args.jobs,
                    datasets=datasets, sample_sha256=hashes, horizons=horizons, model_sha256=training["model_sha256"],
                    exe_sha256=file_hash(exe), platform=platform.platform(), cpu=platform.processor(),
                    accounting="retained auxiliary buffer capacity", epsilon=64)
    manifest["center_unsigned"] = sorted(hashes)
    manifest["batch_size"] = args.batch_size
    validate_datasets(manifest)
    if args.engine == "postgres":
        module = Path(env.get("PGM_POSTGRES_MODULE", exe.with_name("pgm_reuse_backend" +
                      (".dll" if os.name == "nt" else ".so")))).resolve()
        env["PGM_POSTGRES_MODULE"] = str(module)
        manifest["module_sha256"] = file_hash(module)
        manifest["server"] = subprocess.check_output([exe, "--server-version"], env=env, text=True).strip()
    stage.mkdir(parents=True)
    model = stage / "model.tsv"
    shutil.copyfile(model_dir / "model.tsv", model)
    require(file_hash(model) == manifest["model_sha256"], "model changed before evaluation")
    extra = []
    if args.batch_size > 1:
        extra.extend(["--batch-size", str(args.batch_size)])
    if args.rank_dir:
        fit = json.loads((args.rank_dir / "fit.json").read_text(encoding="utf-8"))
        require(fit["rows"] == rows and fit["epsilon"] == 64, "incompatible ridge fit")
        manifest["rank_fit"] = fit
        manifest["rank_fallback"] = "next"
        for key in ("rank", "basic"):
            path = stage / (key + ".tsv")
            shutil.copyfile(args.rank_dir / path.name, path)
            require(file_hash(path) == fit[key]["sha256"], "ridge model hash differs")
            extra.extend(["--" + key + "-model", path])
    (stage / "run.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    def run_trial(item):
        name, rep = item
        out = stage / name / str(rep)
        out.parent.mkdir(exist_ok=True)
        cmd = [exe, "--source", datasets[name], "--rows", str(rows), "--seed", str(args.seed),
               "--horizons", args.horizons, "--first-repeat", str(rep), "--repeats", "1",
               "--output-dir", out, "--metadata-model", model, "--record-key-stats", "1", "--budget-sweep", "1", *extra]
        if name in manifest["center_unsigned"]:
            cmd.extend(["--center-unsigned", "1"])
        start = time.monotonic()
        with out.with_suffix(".log").open("w", encoding="utf-8") as log:
            subprocess.run(cmd, env=env, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, check=True)
        print(f"{args.engine} {name} {rep} {time.monotonic()-start:.1f}s", flush=True)

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        list(pool.map(run_trial, [(name, r) for r in range(args.repeats) for name in datasets]))
    stage.rename(root)


if __name__ == "__main__":
    main()
