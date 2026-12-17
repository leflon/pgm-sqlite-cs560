"""Exercise engine selection, SQL index seeks, native controls and shared workloads."""
import csv
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

from index_study import check_way_trace, run

ROOT = Path(__file__).resolve().parents[1]


def costs(path):
    with path.open(newline="") as f:
        return {(r["phase"], r["repeat"], r["point_queries"], r["range_queries"], r["setup_name"]): r
                for r in csv.DictReader(f)}


def main():
    duckdb = Path(sys.argv[1])
    sqlite = Path(sys.argv[2]) if len(sys.argv) > 2 else None
    selector = ROOT / "scripts/index_cost.py"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # Duplicate runs cross both sparse block and DuckDB vector boundaries.
        keys = [1] + [41] * 2300 + [2**63 - 2] * 17
        source = root / "duplicates.bin"
        source.write_bytes(struct.pack(f"<{len(keys) + 1}Q", len(keys), *keys))
        command = [sys.executable, str(ROOT / "scripts/run_study.py"), "--results-root", str(root)]
        args = ["cost", "--source", str(source), "--sparse-stride", "7", "--repeats", "1",
                "--calibration-session", "10,4", "--session", "12,0", "--session", "0,7", "--session", "5,3"]
        assert "DuckDB v1.4.3" in run(*command, "--engine", "duckdb", "--build-dir", duckdb.parent, *args)
        file = root / "duckdb/cost_sessions.csv"
        original = file.read_bytes()
        duck_rows = costs(file)
        assert len(duck_rows) == 4 * 8
        for key, row in duck_rows.items():
            reference = duck_rows[(*key[:-1], "native_zonemap")]
            assert row["checksum"] == reference["checksum"] and int(row["checksum"]) != 0
            assert int(row["total_ns"]) >= int(row["setup_ns"]) >= int(row["build_time_ns"])
            assert (row["index_bytes"] == "") == row["setup_name"].startswith("native_")
        assert "selected=binary" in run(sys.executable, str(selector), str(file), "--budget-bytes", "0", "--queries", "12")
        if sqlite:
            assert "SQLite" in run(*command, "--engine", "sqlite", "--build-dir", sqlite.parent, *args)
            assert file.read_bytes() == original
            sqlite_rows = costs(root / "sqlite/cost_sessions.csv")
            assert len(sqlite_rows) == 4 * 6
            for key, row in sqlite_rows.items():
                assert row["checksum"] == duck_rows[key]["checksum"], key
                assert row["index_bytes"] == duck_rows[key]["index_bytes"], key

            for option, names in (("--shared-candidates", {"binary", "sparse_stride7", "pgm_eps64"}),
                                  ("--reference-candidates", {"binary", "pgm_eps64", "btree", "native_index"})):
                paired = {}
                for name, exe in (("sqlite", sqlite), ("duckdb", duckdb)):
                    dest = root / option / name
                    run(*command, "--engine", name, "--build-dir", exe.parent, *args, option, "--output-dir", dest)
                    paired[name] = costs(dest / "cost_sessions.csv")
                assert len(paired["sqlite"]) == 4 * len(names)
                assert {k[-1] for k in paired["sqlite"]} == names
                assert list(paired["duckdb"]) == list(paired["sqlite"])
                for key, row in paired["sqlite"].items():
                    other = paired["duckdb"][key]
                    assert row["checksum"] == other["checksum"] == duck_rows[(*key[:-1], "binary")]["checksum"]
                    assert row["index_bytes"] == other["index_bytes"]
                    if key[-1] == "native_index":
                        assert row["index_bytes"] == ""
                    if key[-1] == "btree":
                        assert int(row["index_bytes"]) > 0
                    for observation in (row, other):
                        if "seek_calls" in observation:
                            if key[-1] == "native_index":
                                assert observation["seek_calls"] == observation["seek_ns"] == ""
                            else:
                                assert int(observation["seek_calls"]) == int(row["point_queries"]) + int(row["range_queries"])
                                assert 0 <= int(observation["seek_ns"]) <= int(observation["total_ns"]) - int(observation["setup_ns"])

        bad = subprocess.run([*command, "--engine", "duckdb", "--build-dir", str(duckdb.parent), "planner"],
                             capture_output=True, text=True)
        assert bad.returncode and "--engine sqlite" in bad.stderr and file.read_bytes() == original
        check_way_trace(str(duckdb), selector, root)
    print("DuckDB point/range scans, native controls, OSM coordinates and engine selection passed.")


if __name__ == "__main__":
    main()
