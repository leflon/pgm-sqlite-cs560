"""Check the event planner study across both SQLite statistics builds and DuckDB."""
import csv
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from summarize_event_planner import verify_layouts

VARIANTS = ("sqlite-stat1", "sqlite-stat4", "duckdb")
COMMON_METHODS = {"native", "force_time", "force_device", "exact", "pgm", "histogram"}
HINTS = {"pgm_likelihood", "histogram_likelihood", "exact_likelihood"}


def read_csv(path):
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def main():
    if len(sys.argv) != 4:
        raise SystemExit("usage: event_study.py SQLITE_STAT1 SQLITE_STAT4 DUCKDB")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        fingerprints = set()
        reference = {}
        for variant, exe in zip(VARIANTS, sys.argv[1:]):
            dest = root / variant
            command = [exe, "--rows", "24000", "--seed", "12", "--repeats", "2",
                       "--windows-per-regime", "2", "--output-dir", str(dest)]
            subprocess.run(command, check=True)
            meta = {r["field"]: r["value"] for r in read_csv(dest / "metadata.csv")}
            fingerprints.add(meta["snapshot_fingerprint"])
            assert (meta["n"], meta["seed"], meta["repeats"]) == ("24000", "12", "2")
            if variant.startswith("sqlite"):
                assert variant.split("-")[1].upper() in meta["version"]
            trial_file = dest / "trials.csv"
            trials = read_csv(trial_file)
            expected = COMMON_METHODS if variant == "duckdb" else COMMON_METHODS | HINTS
            assert len(trials) == 6 * 2 * len(expected)
            assert {r["method"] for r in trials} == expected
            for r in trials:
                w = r["window_id"]
                values = (r["lo"], r["hi"], r["device"], r["regime"], r["actual_time_rows"],
                          r["device_rows"], r["matched_rows"], r["checksum"])
                assert reference.setdefault(w, values) == values
                assert (int(r["matched_rows"]) == 0) == (int(r["checksum"]) == 0)
                if r["method"].startswith("force_"):
                    assert r["method"] == "force_" + r["chosen_path"]
                if r["method"] in HINTS:
                    assert r["chosen_path"] in {"time", "device", "scan"}
                if r["method"] in ("exact", "exact_likelihood"):
                    assert r["estimated_time_rows"] == r["actual_time_rows"]

            original = trial_file.read_bytes()
            duplicate = subprocess.run(command, capture_output=True, text=True)
            assert duplicate.returncode != 0 and "already exists" in duplicate.stderr
            assert trial_file.read_bytes() == original
            subprocess.run([*command[:-1], str(root / "shuffled" / variant),
                            "--layout", "shuffled"], check=True)

        assert len(fingerprints) == 1 and len(reference) == 6
        assert sorted(v[3] for v in reference.values()) == ["burst", "burst", "normal", "normal", "quiet", "quiet"]
        subprocess.run([sys.executable, str(ROOT / "scripts/summarize_event_planner.py"), str(root)], check=True)
        verify_layouts(root, root / "shuffled")
        summary = read_csv(root / "event_summary.csv")
        for variant in VARIANTS:
            record = next(r for r in summary if (r["variant"], r["regime"], r["method"]) == (variant, "all", "exact"))
            assert int(record["windows"]) == 6 and float(record["mean_abs_range_error"]) == 0.0


if __name__ == "__main__":
    main()
