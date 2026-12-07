"""Run one SQL engine's benchmark, building its executable on first use."""
import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGETS = {"sqlite": "pgm_index_study", "duckdb": "pgm_duckdb_bench"}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     epilog="Forwarded study arguments: cost|trace|planner, --source, --session, "
                                            "--repeats, --output-dir and related options. Planner uses SQLite.")
    parser.add_argument("--engine", required=True, choices=TARGETS)
    parser.add_argument("--build-dir", type=Path, help="CMake build directory (default: build/study-ENGINE)")
    parser.add_argument("--results-root", type=Path, default=ROOT / "results" / "compare",
                        help="write to ROOT/ENGINE unless --output-dir is supplied")
    args, study_args = parser.parse_known_args()
    if not study_args or study_args[0].startswith("-"):
        study_args.insert(0, "cost")
    if study_args[0] not in {"cost", "trace", "planner"}:
        parser.error("expected study mode cost, trace or planner")
    if args.engine == "duckdb" and study_args[0] == "planner":
        parser.error("the join-planner study uses --engine sqlite")

    target = TARGETS[args.engine]
    build = (args.build_dir or ROOT / "build" / f"study-{args.engine}").resolve()
    filename = target + (".exe" if os.name == "nt" else "")
    paths = [build / filename, build / "Release" / filename]
    executable = next((p for p in paths if p.is_file()), None)
    if executable is None:
        configure = ["cmake", "-S", str(ROOT), "-B", str(build), "-DCMAKE_BUILD_TYPE=Release",
                     f"-DPGM_BUILD_{args.engine.upper()}=ON"]
        if not (build / "CMakeCache.txt").exists() and args.engine == "duckdb":
            configure.append("-DPGM_BUILD_SQLITE=OFF")
        subprocess.run(configure, check=True)
        subprocess.run(["cmake", "--build", str(build), "--config", "Release", "--target", target], check=True)
        executable = next((p for p in paths if p.is_file()), None)
        if executable is None:
            parser.error(f"build completed but {filename} was not found in {build} or its Release directory")

    if "--output-dir" not in study_args:
        study_args.extend(["--output-dir", str(args.results_root / args.engine)])
    return subprocess.run([str(executable), *study_args]).returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as exc:
        sys.exit(exc.returncode)
