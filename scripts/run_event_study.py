"""Run the matched SQLite STAT1/STAT4 and DuckDB event-window study on two snapshots."""
import argparse
import os
import subprocess
from pathlib import Path

from summarize_event_planner import VARIANTS, summarize, verify_layouts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", required=True, type=Path)
    parser.add_argument("--results-root", required=True, type=Path)
    parser.add_argument("--rows", default=1_000_000, type=int)
    parser.add_argument("--repeats", default=5, type=int)
    parser.add_argument("--windows-per-regime", default=8, type=int)
    parser.add_argument("--seed", default=560, type=int)
    parser.add_argument("--replication-seed", default=2026, type=int)
    parser.add_argument("--layout", choices=("both", "chronological", "shuffled"), default="both")
    args = parser.parse_args()
    if args.seed == args.replication_seed:
        parser.error("choose different seeds for the two snapshots")
    final = args.results_root.resolve()
    partial = final.with_name(final.name + ".partial")
    if final.exists() or partial.exists():
        parser.error("choose a fresh results root")
    executables = {}
    for variant in VARIANTS:
        name = "pgm_event_" + variant.replace("-", "_") + (".exe" if os.name == "nt" else "")
        paths = [p / name for p in (args.build_dir, args.build_dir / "Release")]
        exe = next((p for p in paths if p.is_file()), None)
        if exe is None:
            parser.error(f"build {name} with PGM_BUILD_EVENT_STUDY enabled first")
        executables[variant] = exe.resolve()
    partial.mkdir(parents=True)
    layouts = ("chronological", "shuffled") if args.layout == "both" else (args.layout,)
    for layout in layouts:
        base = partial / "shuffled" if args.layout == "both" and layout == "shuffled" else partial
        for seed, root in ((args.seed, base), (args.replication_seed, base / "replication")):
            for variant, exe in executables.items():
                subprocess.run([exe, "--output-dir", root / variant, "--seed", str(seed), "--layout", layout,
                                "--rows", str(args.rows), "--repeats", str(args.repeats),
                                "--windows-per-regime", str(args.windows_per_regime)], check=True)
            summarize(root)
    if args.layout == "both":
        verify_layouts(partial, partial / "shuffled")
        verify_layouts(partial / "replication", partial / "shuffled" / "replication")
    partial.rename(final)
    print(f"Verified both snapshots ({', '.join(layouts)}) and saved {final}")


if __name__ == "__main__":
    main()
