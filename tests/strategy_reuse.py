"""Verify a live selector and three fixed indexes on the same stream of duplicate keys."""
import csv
from itertools import permutations
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from run_metadata_study import load_profile, predict


CANDIDATES = ("binary", "pgm64", "sparse123")
HORIZONS = (5, 19, 37)
REPEATS, SEED, CAL_QUERIES, ROWS = 2, 12, 8, 2305


def read(path):
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def check_balanced(exe, root):
    flags = [exe, "--source", "dense", "--rows", "31", "--seed", "9050", "--record-key-stats", "1",
             "--repeats", "12", "--calibration-queries", "4", "--horizons", "2"]
    runs = {}
    for mode, options in (("ordinary", []), ("balanced", ["--balanced-calibration", "1"])):
        dest = root / mode
        subprocess.run([*flags, *options, "--output-dir", str(dest)], check=True, stdout=subprocess.PIPE)
        probes = read(dest / "calibration.csv")
        order = [tuple(row["candidate"] for row in sorted(
            (s for s in probes if int(s["repeat"]) == rep), key=lambda r: int(r["cal_order"])))
            for rep in range(12)]
        if mode == "balanced":
            for cycle in (order[:6], order[6:]):
                assert set(cycle) == set(permutations(CANDIDATES))
            profile = load_profile(dest, queries=4, repeats=12)
            for h in (1, 1000, 1000000):
                differences = {name: [] for name in CANDIDATES}
                for rep in range(12):
                    costs = {p["candidate"]: int(p["setup_ns"]) + h * int(p["read_ns"]) / 4
                             for p in probes if int(p["repeat"]) == rep}
                    for name in CANDIDATES:
                        differences[name].append(costs[name] - costs["binary"])
                expected = min(CANDIDATES, key=lambda c: median(differences[c]))
                assert predict({"fixture": profile}, (0, 0, 0), h) == ("fixture", expected)
        runs[mode] = ({(r["repeat"], r["candidate"]): (r["cal_seed"], r["checksum"]) for r in probes},
                      {(r["repeat"], r["arm"]): (r["eval_seed"], r["checksum"], r["run_order"])
                       for r in read(dest / "trials.csv") if r["arm"] != "selector"})
    assert runs["ordinary"] == runs["balanced"]
    invalid = root / "incomplete"
    proc = subprocess.run([*flags, "--balanced-calibration", "1", "--repeats", "5",
                           "--output-dir", str(invalid)], capture_output=True)
    assert proc.returncode and b"groups of six" in proc.stderr and not invalid.exists()
    return order


def check(exe, source, dest):
    cmd = [exe, "--source", str(source), "--rows", str(ROWS), "--seed", str(SEED),
           "--repeats", str(REPEATS), "--calibration-queries", str(CAL_QUERIES),
           "--horizons", ",".join(map(str, HORIZONS)), "--output-dir", str(dest)]
    subprocess.run(cmd, check=True)
    probes, trials = read(dest / "calibration.csv"), read(dest / "trials.csv")
    assert len(probes) == REPEATS * len(CANDIDATES)
    assert len(trials) == REPEATS * len(HORIZONS) * (len(CANDIDATES) + 1)
    assert all(r["dataset"] == str(source) and int(r["n"]) == ROWS and int(r["seed"]) == SEED
               for r in probes + trials)
    # Every lookup matches all rows, including duplicates past a DuckDB result chunk.
    checksum_per_query = sum(10 * i + 2 for i in range(ROWS))
    protocol = {}
    for rep in range(REPEATS):
        samples = {r["candidate"]: r for r in probes if int(r["repeat"]) == rep}
        assert set(samples) == set(CANDIDATES)
        assert {int(r["cal_order"]) for r in samples.values()} == set(range(len(CANDIDATES)))
        fit = int(samples["binary"]["calibration_ns"])
        for name, s in samples.items():
            assert int(s["cal_seed"]) == SEED + 2 * rep and int(s["cal_queries"]) == CAL_QUERIES
            assert int(s["checksum"]) == CAL_QUERIES * checksum_per_query
            assert int(s["calibration_ns"]) == fit and 0 <= int(s["index_bytes"]) <= 65536
            protocol[rep, name, "cal"] = (s["cal_order"], s["index_bytes"], s["checksum"])
        assert fit >= sum(int(r["setup_ns"]) + int(r["read_ns"]) for r in samples.values())
        prev = {}
        for h in HORIZONS:
            records = {r["arm"]: r for r in trials if int(r["repeat"]) == rep and int(r["queries"]) == h}
            assert set(records) == {*CANDIDATES, "selector"}
            # Reconstruct the choice without any held-out timings.
            expected = min(CANDIDATES, key=lambda k: int(samples[k]["setup_ns"]) * CAL_QUERIES
                           + int(samples[k]["read_ns"]) * h)
            assert records["selector"]["chosen"] == expected
            assert records["selector"]["run_order"] != records[expected]["run_order"]
            for arm, r in records.items():
                candidate = r["chosen"]
                assert int(r["eval_seed"]) == SEED + 2 * rep + 1
                assert int(r["checksum"]) == h * checksum_per_query
                assert r["index_bytes"] == samples[candidate]["index_bytes"]
                assert int(r["calibration_ns"]) == (fit if arm == "selector" else 0)
                if arm != "selector":
                    assert candidate == arm and int(r["selection_ns"]) == 0
                    protocol[rep, arm, h] = (r["run_order"], r["checksum"], r["eval_seed"])
                assert int(r["total_ns"]) == sum(int(r[k]) for k in (
                    "calibration_ns", "selection_ns", "setup_ns", "read_ns"))
                key = arm, candidate
                if key in prev:
                    old = prev[key]
                    assert (r["run_order"], r["setup_ns"]) == (old["run_order"], old["setup_ns"])
                    assert int(r["read_ns"]) >= int(old["read_ns"])
                prev[key] = r

    saved = (dest / "trials.csv").read_bytes()
    rerun = subprocess.run(cmd, capture_output=True)
    assert rerun.returncode and (dest / "trials.csv").read_bytes() == saved
    return protocol


def main():
    if not sys.argv[1:]:
        raise SystemExit("provide one or more reuse study executables")
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
        root = Path(tmp)
        source = root / "duplicate keys.bin"
        source.write_bytes(struct.pack("<Q", ROWS) + struct.pack("<Q", 42) * ROWS)
        reference = None
        for i, executable in enumerate(sys.argv[1:]):
            protocol = check(executable, source, root / f"engine-{i}")
            schedule = check_balanced(executable, root / f"order-{i}")
            assert reference is None or (protocol, schedule) == reference
            reference = protocol, schedule
    print("Verified strategy choice, balanced calibration, held-out workloads and duplicate results.")


if __name__ == "__main__":
    main()
