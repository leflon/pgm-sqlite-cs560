"""Build both engines in Release and run their shared cost and OSM experiments."""
import argparse
import subprocess
import sys
from pathlib import Path

from run_study import ROOT, TARGETS


POINT_DATA = {"facebook": "data/fb_200M_uint64", "wikipedia": "data/wiki_ts_200M_uint64"}
OSM_NODES = "data/osm_dc_nodes.bin"
OSM_WAYS = "data/osm_dc_highways.tsv"


def workloads(build, profile_build=None):
    cost = ["cost", "--shared-candidates", "--n", "1000000", "--seed", "560", "--sparse-stride", "123"]
    for name, source in POINT_DATA.items():
        yield name, build, [*cost, "--source", source, "--calibration-session", "20000,256", "--repeats", "7",
                            "--session", "1000,0", "--session", "10000,0", "--session", "100000,0", "--session", "400000,0"]
    for name, small, large in (("range", "0,20", "0,200"), ("mixed", "1000,20", "10000,200")):
        yield name, build, [*cost, "--source", POINT_DATA["facebook"], "--calibration-session", "200,16",
                            "--repeats", "3", "--session", small, "--session", large]
    for name, source in POINT_DATA.items():
        yield f"reference/{name}", build, [
            "cost", "--reference-candidates", "--source", source, "--n", "1000000", "--seed", "560",
            "--calibration-session", "200,16", "--session", "1000,20", "--repeats", "3",
        ]
    for order in ("way", "shuffled"):
        for queries in (500, 20000):
            yield f"osm/{order}-{queries}", build, [
                "trace", "--source", f"osm:{OSM_NODES}", "--ways", OSM_WAYS, "--seed", "560",
                "--budget-bytes", "65536", "--calibration-queries", "120", "--queries", str(queries),
                "--order", order, "--repeats", "3",
            ]
    if profile_build:
        for name, source in POINT_DATA.items():
            yield f"seek/{name}", profile_build, [*cost, "--source", source, "--calibration-session", "200,16",
                                                  "--repeats", "4", "--session", "10000,0"]


def build_engines(directory, profile_seeks):
    subprocess.run(["cmake", "-S", str(ROOT), "-B", str(directory), "-DCMAKE_BUILD_TYPE=Release",
                    "-DPGM_BUILD_SQLITE=ON", "-DPGM_BUILD_DUCKDB=ON",
                    f"-DPGM_PROFILE_SEEKS={'ON' if profile_seeks else 'OFF'}"], check=True)
    subprocess.run(["cmake", "--build", str(directory), "--config", "Release", "--target", *TARGETS.values()],
                   check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", type=Path, default=ROOT / "build" / "paired-study",
                        help="shared CMake build directory")
    parser.add_argument("--profile-build-dir", type=Path,
                        help="additional CMake build for measuring time inside each index seek")
    parser.add_argument("--results-root", type=Path, default=ROOT / "results" / "paired-study",
                        help="new directory for the complete comparison")
    args = parser.parse_args()
    build = args.build_dir.resolve()
    profile_build = args.profile_build_dir.resolve() if args.profile_build_dir else None
    if profile_build == build:
        parser.error("choose distinct directories for the timed and profiled builds")
    destination = args.results_root.resolve()
    staging = destination.with_name(destination.name + ".partial")
    if destination.exists() or staging.exists():
        parser.error(f"choose a fresh --results-root ({destination} or {staging} already exists)")
    for filename in (*POINT_DATA.values(), OSM_NODES, OSM_WAYS):
        if not (ROOT / filename).is_file():
            parser.error(f"missing input {filename}. See the dataset setup in README.md")

    build_engines(build, profile_seeks=False)
    if profile_build:
        build_engines(profile_build, profile_seeks=True)
    staging.mkdir(parents=True)
    for name, run_build, study_args in workloads(build, profile_build):
        for engine in TARGETS:
            print(f"Running {name} ({engine})", flush=True)
            subprocess.run([sys.executable, str(ROOT / "scripts/run_study.py"), "--engine", engine,
                            "--build-dir", str(run_build), "--results-root", str(staging / name), *study_args],
                           cwd=ROOT, check=True)
    subprocess.run([sys.executable, str(ROOT / "scripts/summarize_paired_study.py"), str(staging)],
                   cwd=ROOT, check=True)
    staging.rename(destination)
    print(f"Saved paired study to {destination}")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        sys.exit(exc.returncode)
