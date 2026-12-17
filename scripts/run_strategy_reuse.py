"""Measure a live binary/PGM/sparse selector and the three fixed policies."""
import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
from pathlib import Path
from time import perf_counter

from run_paired_study import POINT_DATA
from run_study import ROOT
from summarize_strategy_reuse import ENGINES, SQLITE_DUCKDB


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", required=True, type=Path)
    parser.add_argument("--engine", choices=(*ENGINES, "both", "all"), default="both",
                        help="one engine, both embedded engines (default), or all three")
    parser.add_argument("--results-root", required=True, type=Path)
    parser.add_argument("--rows", type=int, default=1_000_000)
    parser.add_argument("--seed", type=int, default=560)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--calibration-queries", type=int, default=2048)
    parser.add_argument("--horizons", default="1000,10000,100000,400000,1000000")
    args = parser.parse_args()
    root = args.results_root.resolve()
    staging = root.with_name(root.name + ".partial")
    if root.exists() or staging.exists():
        parser.error("choose a fresh results directory")
    for source in POINT_DATA.values():
        if not (ROOT / source).is_file():
            parser.error(f"missing SOSD input: {source}")
    selected = {"both": SQLITE_DUCKDB, "all": ENGINES}.get(args.engine, (args.engine,))
    engines = {}
    for name in selected:
        exe = "reuse_" + name + (".exe" if os.name == "nt" else "")
        locations = (args.build_dir / exe, args.build_dir / "Release" / exe)
        binary = next((p for p in locations if p.is_file()), None)
        if binary is None:
            parser.error(f"missing {exe} in {args.build_dir}")
        engines[name] = binary.resolve()
    pg_env = os.environ.copy()
    modules_sha256 = {}
    if "postgres" in engines:
        suffix = ".dll" if os.name == "nt" else ".so"
        default_module = engines["postgres"].with_name("pgm_reuse_backend" + suffix)
        module = Path(pg_env.get("PGM_POSTGRES_MODULE", str(default_module))).resolve()
        if not module.is_file():
            parser.error(f"missing PostgreSQL benchmark module: {module}")
        pg_env["PGM_POSTGRES_MODULE"] = str(module)
        modules_sha256["postgres"] = hashlib.sha256(module.read_bytes()).hexdigest()
    common = ["--rows", str(args.rows), "--seed", str(args.seed), "--repeats", str(args.repeats),
              "--calibration-queries", str(args.calibration_queries), "--horizons", args.horizons]
    staging.mkdir(parents=True)
    manifest = {
        "platform": platform.platform(), "cpu": platform.processor(), "options": common, "datasets": POINT_DATA,
        "sha256": {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in engines.items()},
        "elapsed_seconds": {},
    }
    if modules_sha256:
        manifest["modules_sha256"] = modules_sha256
        version = subprocess.check_output([engines["postgres"], "--server-version"], env=pg_env, text=True)
        manifest["server_versions"] = {"postgres": version.strip()}
    for name, exe in engines.items():
        for dataset, source in POINT_DATA.items():
            print(f"Running {name} on {dataset}", flush=True)
            start = perf_counter()
            subprocess.run([exe, "--source", source, *common, "--output-dir", staging / dataset / name],
                           cwd=ROOT, check=True, env=pg_env if name == "postgres" else None)
            manifest["elapsed_seconds"][f"{dataset}/{name}"] = perf_counter() - start
            (staging / "run.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    subprocess.run([sys.executable, "-B", str(ROOT / "scripts/summarize_strategy_reuse.py"), staging], check=True)
    staging.rename(root)
    print(f"Verified strategy reuse study in {root}")


if __name__ == "__main__":
    main()
