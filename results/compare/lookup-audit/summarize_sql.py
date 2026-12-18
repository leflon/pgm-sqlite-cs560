"""Check the instrumented 400k sessions against the original workload and split paired times."""
import csv
from pathlib import Path


root = Path(__file__).resolve().parent


def read(path):
    with path.open(encoding="utf8", newline="") as stream:
        return list(csv.DictReader(stream))


def main():
    data = read(root / "sql_400k_before.csv")
    assert len(data) == 8
    summary = []
    for dataset, source in (("facebook", "data/fb_200M_uint64"), ("wikipedia", "data/wiki_ts_200M_uint64")):
        original = read(root.parent / "point-crossover-20261207" / dataset / "duckdb" / "cost_sessions.csv")
        original_checks = {(int(r["seed"]), r["setup_name"]): r["checksum"] for r in original
                           if r["phase"] == "heldout" and r["point_queries"] == "400000"}
        for seed in (562, 566):
            pair = {r["strategy"]: r for r in data if r["dataset"] == source and int(r["seed"]) == seed}
            assert set(pair) == {"binary", "pgm_eps64"}
            for strategy, row in pair.items():
                assert row["checksum"] == original_checks[seed, strategy]
                assert all(int(row[k]) == 400000 for k in ("queries", "binds_after_prepare", "inits", "seeks"))
                assert int(row["seek_ns"]) <= int(row["sql_ns"])
                assert int(row["build_ns"]) <= int(row["setup_ns"])
            binary, pgm = pair["binary"], pair["pgm_eps64"]

            def savings_ms(field):
                return (int(binary[field]) - int(pgm[field])) / 1e6

            lookup = savings_ms("seek_ns")
            setup = savings_ms("setup_ns")
            read_time = savings_ms("sql_ns")
            summary.append({
                "dataset": dataset, "seed": seed, "queries": 400000,
                "binary_seek_ms": int(binary["seek_ns"]) / 1e6, "pgm_seek_ms": int(pgm["seek_ns"]) / 1e6,
                "binary_minus_pgm_seek_ms": lookup, "binary_minus_pgm_setup_ms": setup,
                "binary_minus_pgm_read_excluding_seek_ms": read_time - lookup,
                "binary_minus_pgm_session_ms": read_time + setup,
            })
    with (root / "sql_400k_paired.csv").open("w", encoding="utf8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=summary[0])
        writer.writeheader()
        writer.writerows(summary)


if __name__ == "__main__":
    main()
