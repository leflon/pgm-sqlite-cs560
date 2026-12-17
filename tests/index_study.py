"""Integration checks against the repository's SQLite shell, extension and study binary."""
import csv
import math
import re
import runpy
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from summarize_paired_study import summarize_trace


def run(*args, **kwargs):
    return subprocess.run(args, check=True, capture_output=True, text=True, **kwargs).stdout


def check_way_tags():
    parse = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/prepare_osm.py"))["parse_primitive_block"]

    def field(number, payload):
        # This small PBF fixture uses one-byte field lengths and varints.
        return bytes([number * 8 + 2, len(payload)]) + payload

    strings = b"".join(field(1, name) for name in (b"", b"building", b"highway", b"residential"))
    refs = field(8, bytes([20, 10])) + field(8, bytes([3]))  # delta-coded 10, 15, 13
    tagged = bytes([8, 1]) + field(2, bytes([2])) + field(3, bytes([3])) + refs
    other = bytes([8, 2]) + field(2, bytes([1])) + field(3, bytes([2])) + refs
    _, ways = parse(field(1, strings) + field(2, field(3, tagged) + field(3, other)))
    assert ways == [(1, [10, 15, 13], True), (2, [10, 15, 13], False)]


def check_way_trace(study, selector, root):
    nodes = root / "nodes.bin"
    nodes.write_bytes(struct.pack("<Q", 40) + b"".join(struct.pack("<qdd", k, k / 2, -k / 8)
                                                       for k in range(40)))
    ways = root / "ways.tsv"
    # Distinct ways can legitimately share a node. Both sample lengths end mid-way.
    ways.write_text("way_id\tnode_ids\n" + "".join(
        f"{100 + i}\t0 {i + 1} {i + 2} {i + 3}\n" for i in range(12)))
    command = [study, "trace", "--source", "osm:" + str(nodes), "--ways", str(ways),
               "--calibration-queries", "5", "--queries", "13", "--repeats", "2",
               "--output-dir", str(root)]
    output = root / "trace.csv"
    for order in ("way", "shuffled"):
        run(*command, "--order", order, "--budget-bytes", "512")
        with output.open() as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 6
        for rep in ("0", "1"):
            trial = [r for r in rows if r["repeat"] == rep]
            selected, = [r for r in trial if r["selected"] == "1"]
            assert selected["setup_name"] == min(trial, key=lambda r: (
                int(r["train_setup_ns"]) + int(r["train_read_ns"]) * 13 / 5,
                int(r["index_bytes"]), r["setup_name"]))["setup_name"]
            assert int(selected["policy_total_ns"]) == int(selected["calibration_wall_ns"]) + int(selected["heldout_total_ns"])
            assert int(selected["calibration_wall_ns"]) >= sum(int(r["train_setup_ns"]) + int(r["train_read_ns"]) for r in trial)
            for r in trial:
                assert int(r["heldout_total_ns"]) == int(r["heldout_setup_ns"]) + int(r["heldout_read_ns"])
                assert math.isclose(float(r["predicted_ns"]), int(r["train_setup_ns"]) + int(r["train_read_ns"]) * 13 / 5)
                assert (r["calibration_ways"], r["heldout_ways"]) == ("2", "4")
                def way_ids(prefix):
                    start = int(r[prefix + "_first_way"]) - 100
                    return [(start + k) % 12 + 100 for k in range(int(r[prefix + "_ways"]))]
                train, test = way_ids("calibration"), way_ids("heldout")
                assert not set(train).intersection(test)
                assert (train[-1], test[-1]) == (int(r["calibration_last_way"]), int(r["heldout_last_way"]))
        pooled = run(sys.executable, str(selector), str(output), "--budget-bytes", "512")
        assert "one_shot_trials=2" in pooled and "fixed_binary_median_ms=" in pooled
    limited_flags = [*command, "--budget-bytes", "8", "--seed", "560", "--order", "way"]
    run(*limited_flags)
    with output.open() as f:
        limited = list(csv.DictReader(f))
    assert all(r["eligible"] == "0" and not r["heldout_total_ns"] and r["train_read_ns"] == "0"
               for r in limited if r["setup_name"] == "pgm_eps64")
    # Exercise the paired report's handling of blank fields with identical input files.
    for engine in ("sqlite", "duckdb"):
        directory = root / "limited" / engine
        directory.mkdir(parents=True)
        (directory / "trace.csv").write_bytes(output.read_bytes())
    summaries = list(summarize_trace(root, "limited", limited_flags))
    assert len(summaries) == 2 and all(r["pgm_eligible"] == "0" and r["pgm_ms"] == ""
                                       and r["sparse_ms"] != "" for r in summaries)
    run(*command, "--budget-bytes", "0")
    with output.open() as f:
        forced = list(csv.DictReader(f))
    assert len(forced) == 2 and all(r["setup_name"] == "binary" and r["calibration_wall_ns"] == "0"
                                    and r["policy_total_ns"] == r["heldout_total_ns"] for r in forced)
    assert "calibration_skipped=" in run(sys.executable, str(selector), str(output), "--budget-bytes", "0")
    previous = output.read_bytes()
    bad = subprocess.run([*command, "--queries", "100"], capture_output=True, text=True)
    assert bad.returncode and "too few disjoint ways" in bad.stderr and output.read_bytes() == previous
    with ways.open("a") as f:
        f.write("100\t1 2\n")
    bad = subprocess.run(command, capture_output=True, text=True)
    assert bad.returncode and "duplicate highway way ID" in bad.stderr


def check_integer_affinity(shell, load, source):
    # Compare rows with duplicate keys, including values bound through a join.
    values = ["NULL", "45", "45.0", "45.5", "-0.5", "'45'", "' 4.5e1 '", "'45.5'",
              "'45xyz'", "''", "X'3435'", "1e999", "-1e999", "9223372036854775807",
              "9223372036854775808", "-9223372036854775808", "-9223372036854775809",
              "9.223372036854775e18", "-9.223372036854778e18"]
    predicates = [f"key {op} {v}" for op in ("=", ">", ">=", "<", "<=") for v in values]
    predicates += ["key >= 10.5 AND key < 14.1", "key BETWEEN NULL AND 15", "key BETWEEN 0 AND NULL",
                   "key > 11.0 AND key <= '14.0'", "key IN (NULL, 13.5, '14', X'31')"]
    for strategy in ("binary,0", "sparse,2", "pgm,64"):
        sql = [f"CREATE VIRTUAL TABLE v USING pgm_vtab({strategy},'{source.as_posix()}')",
               "CREATE TABLE native(key INTEGER, val INTEGER)", "INSERT INTO native SELECT * FROM v",
               "CREATE TABLE inputs(x)", "INSERT INTO inputs VALUES " + ",".join(f"({v})" for v in values)]
        for pred in predicates:
            query = "SELECT group_concat(key, ',') FROM (SELECT key FROM {} WHERE " + pred + " ORDER BY key)"
            sql.append(f"SELECT ({query.format('v')}) IS ({query.format('native')})")
        for op in ("=", ">", ">=", "<", "<="):
            sql.append(f"SELECT (SELECT count(*) FROM v WHERE key {op} inputs.x) = "
                       f"(SELECT count(*) FROM native WHERE key {op} inputs.x) FROM inputs")
        actual = run(shell, "-batch", "-bail", "-cmd", load, ":memory:", input=";\n".join(sql) + ";\n")
        rows = actual.splitlines()
        assert len(rows) == len(predicates) + 5 * len(values)
        for i, row in enumerate(rows):
            assert row == "1", (strategy, predicates[i] if i < len(predicates) else i)


def main():
    study, shell, extension = sys.argv[1:]
    check_way_tags()
    selector = Path(__file__).resolve().parents[1] / "scripts/index_cost.py"
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = root / "keys.bin"
        keys = [k // 3 for k in range(150)]
        source.write_bytes(struct.pack(f"<{len(keys) + 1}Q", len(keys), *keys))
        load = f'.load "{Path(extension).as_posix()}" sqlite3_pgmvtab_init'
        check_integer_affinity(shell, load, source)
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

        # Runs of three equal keys cross stride-two fences; the final block is partial at stride seven.
        for stride in (1, 2, 7, 256):
            create = f"CREATE VIRTUAL TABLE s USING pgm_vtab(sparse,{stride},'{source.as_posix()}');"
            sql = ("SELECT count(*) FROM s WHERE key=10; SELECT count(*) FROM s WHERE key>47;"
                   "SELECT count(*) FROM s WHERE key>=10 AND key<12; SELECT count(*) FROM s WHERE key=84;"
                   "SELECT pgm_vtab_index_bytes('s');")
            result = run(shell, "-batch", "-bail", "-cmd", load, ":memory:", create + sql).splitlines()
            assert result == ["3", "6", "6", "0", str(8 * math.ceil(len(keys) / stride))]
        invalid = subprocess.run([shell, "-batch", "-bail", "-cmd", load, ":memory:",
                                  "CREATE VIRTUAL TABLE s USING pgm_vtab(sparse,-2,'dense:10');"],
                                 capture_output=True, text=True)
        assert invalid.returncode and "stride" in invalid.stderr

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
        assert "sparse_stride256" in run(sys.executable, str(selector), str(root / "cost_sessions.csv"),
                                         "--budget-bytes", "64")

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
        check_way_trace(study, selector, root)
    print("Sparse bounds, index selection, disjoint highway trials, planner bounds and joins passed.")


if __name__ == "__main__":
    main()
