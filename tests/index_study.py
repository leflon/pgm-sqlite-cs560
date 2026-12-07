"""Integration checks against the repository's SQLite shell, extension and study binary."""
import csv
import re
import struct
import subprocess
import sys
import tempfile
from pathlib import Path


def run(*args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, text=True, **kwargs).stdout


def main():
    study, shell, extension = sys.argv[1:]
    selector = Path(__file__).resolve().parents[1] / "scripts/index_cost.py"
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "keys.bin"
        keys = [k // 3 for k in range(150)]
        source.write_bytes(struct.pack(f"<{len(keys) + 1}Q", len(keys), *keys))
        load = f'.load "{Path(extension).as_posix()}" sqlite3_pgmvtab_init'
        for mode in ("fixed", "histogram", "pgm"):
            create = f"CREATE VIRTUAL TABLE v USING pgm_vtab(pgm,16,'{source.as_posix()}',0,{mode});"
            statements = [
                "SELECT count(*) FROM v WHERE key >= 10 AND key < 12",
                "SELECT count(*) FROM v WHERE key > 10 AND key <= 12",
                "SELECT count(*) FROM v WHERE key = 10",
                "SELECT count(*) FROM v WHERE key > 9223372036854775807",
                "SELECT count(*) FROM v WHERE key < -9223372036854775808",
                "SELECT count(*) FROM v WHERE key <= 9223372036854775807",
                "SELECT count(*) FROM v WHERE key=9223372036854775807",
                "SELECT count(*) FROM v WHERE key >= 13 AND key < 12",
            ]
            data = run(shell, "-batch", "-bail", "-cmd", load, ":memory:",
                       create + ";".join(statements)).splitlines()
            assert data == ["6", "6", "3", "0", "0", "150", "0", "0"], (mode, data)
            unknown = run(shell, "-batch", "-bail", "-cmd", load, ":memory:",
                          create + "EXPLAIN QUERY PLAN SELECT * FROM v WHERE key >= ? AND key < ?")
            assert "rows=100" in unknown, (mode, unknown)
            literal = run(shell, "-batch", "-bail", "-cmd", load, ":memory:",
                          f"CREATE VIRTUAL TABLE d USING pgm_vtab(pgm,16,'dense:1000',0,{mode});"
                          "EXPLAIN QUERY PLAN SELECT * FROM d WHERE key > 141 AND key <= 148;")
            assert int(re.search(r":rows=(\d+)", literal)[1]) == (100 if mode == 'fixed' else 7), (mode, literal)
            empty = run(shell, "-batch", "-bail", "-cmd", load, ":memory:",
                        f"CREATE VIRTUAL TABLE e USING pgm_vtab(pgm,16,'dense:0',0,{mode});"
                        "SELECT count(*) FROM e WHERE key BETWEEN 1 AND 4;")
            assert empty.strip() == "0", empty

        legacy = run(shell, "-batch", "-bail", "-cmd", load, ":memory:",
                     "CREATE VIRTUAL TABLE d USING pgm_vtab(pgm,16,'dense:1000');"
                     "EXPLAIN QUERY PLAN SELECT * FROM d WHERE key >= 42 AND key < 48;")
        assert "VIRTUAL TABLE" in legacy and "rows=" not in legacy, legacy

        run(study, "planner", "--source", str(source), "--repeats", "1", "--output-dir", temp)
        with (root / "planner.csv").open() as file:
            rows = list(csv.DictReader(file))
        assert len(rows) == 27 and all("VIRTUAL TABLE" in r["join_plan"] for r in rows)
        for bounds in {(r["lo"], r["hi"]) for r in rows}:
            assert len({r["join_rows"] for r in rows if (r["lo"], r["hi"]) == bounds}) == 1
        run(study, "cost", "--source", "dense", "--n", "120", "--session", "20,2",
            "--repeats", "2", "--output-dir", temp)
        chosen = run(sys.executable, str(selector), str(root / "cost_sessions.csv"), "--budget-bytes", "0")
        assert "selected=binary" in chosen and "heldout_fastest=binary" in chosen

        summary = root / "summary.csv"
        summary.write_text("dataset,n,setup_name,index_bytes,build_time_ns,point_mean_ns,range_mean_ns\n"
                           "d,10,binary,0,0,20,100\nd,10,pgm_eps64,100,200,10,200\n")
        def choice(count, share):
            return run(sys.executable, str(selector), str(summary), "--budget-bytes", "100",
                       "--queries", str(count), "--range-share", str(share))
        assert "selected=binary" in choice(19, 0)
        assert "selected=binary" in choice(20, 0)  # equal time, prefer smaller index
        assert "selected=pgm_eps64" in choice(21, 0)
        assert "from 20" in choice(21, 0)
        assert re.search(r"pgm_eps64,100,[^,]+,never,", choice(1000, 1))

        # A faster held-out competitor must be reported without influencing the model's choice.
        trials = root / "trials.csv"
        trials.write_text("dataset,n,phase,setup_name,index_bytes,setup_ns,point_queries,range_queries,"
                          "point_total_ns,range_total_ns,total_ns\n"
                          "d,10,calibration,binary,0,10,100,10,2000,1500,3510\n"
                          "d,10,calibration,pgm_eps64,100,50,100,10,1000,1500,2550\n"
                          "d,10,heldout,binary,0,10,100,0,,,1000\n"
                          "d,10,heldout,pgm_eps64,100,50,100,0,,,2000\n")
        result = run(sys.executable, str(selector), str(trials), "--budget-bytes", "100")
        assert "selected=pgm_eps64" in result and "heldout_fastest=binary" in result, result
    print("Index selector, held-out sessions, planner bounds and joins passed.")


if __name__ == "__main__":
    main()
