"""Exercise metadata-only choices, the byte budget and result checksums via the SQL engines."""
import csv
import hashlib
from io import BytesIO
import math
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from run_metadata_study import heldout_cells, load_frozen_model
from prepare_sosd_holdout import sample
from summarize_budget_study import DATASETS, aggregate, controls, score_cell, validate_datasets
from fit_rank_cost import (FEATURES, STRIDES, TARGETS, calibration_rows, fit, paired_rounds, ridge,
                           evaluate, strides_for, targets_for)
from summarize_rank_study import predict as rank_predict

HORIZONS = (5, 19, 37)
SEED, REPEATS, ROWS = 7860, 2, 2305
STATS = ("duplicate", "local_bend", "span_skew")


def records(path):
    with path.open(newline="", encoding="utf-8") as src:
        return list(csv.DictReader(src))


def command(exe, source, n, model, out):
    return [exe, "--source", str(source), "--rows", str(n), "--seed", str(SEED), "--repeats", str(REPEATS),
            "--horizons", ",".join(map(str, HORIZONS)), "--record-key-stats", "1",
            "--metadata-model", str(model), "--output-dir", str(out)]


def run_case(exe, root, source, n, model, name, requested, chosen, duplicate=0, control=None):
    out = root / name
    flags = ["--metadata-control", control] if control else []
    subprocess.run(command(exe, source, n, model, out) + flags, check=True)
    assert not (out / "calibration.csv").exists()
    stats, = records(out / "key_stats.csv")
    assert abs(float(stats["duplicate"]) - duplicate) < 1e-12
    assert abs(float(stats["local_bend"])) < 1e-12 and abs(float(stats["span_skew"])) < 1e-12
    rows = records(out / "metadata.csv")
    assert len(rows) == REPEATS * len(HORIZONS)
    controls = {}
    if control:
        control_rows = records(out / "control.csv")
        controls = {(int(c["repeat"]), int(c["queries"])): c for c in control_rows}
        assert len(controls) == len(control_rows) == len(rows)
    else:
        assert not (out / "control.csv").exists()
    result = {}
    metadata_first = {}
    for r in rows:
        key = int(r["repeat"]), int(r["queries"])
        rep, horizon = key
        assert key not in result and 0 <= rep < REPEATS and horizon in HORIZONS
        assert int(r["n"]) == n and int(r["seed"]) == SEED and int(r["eval_seed"]) == SEED + 2 * rep + 1
        assert r["profile"] == name and r["requested"] == requested[horizon] and r["chosen"] == chosen[horizon]
        assert 0 <= int(r["index_bytes"]) <= 65536 and (int(r["index_bytes"]) == 0) == (r["chosen"] == "binary")
        assert all(float(r[k]) == float(stats[k]) for k in STATS)
        times = [int(r[k]) for k in ("decision_ns", "setup_ns", "read_ns")]
        assert min(times) >= 0 and int(r["total_ns"]) == sum(times)
        if duplicate:
            assert int(r["checksum"]) == horizon * sum(10 * i + 2 for i in range(n))
        if control:
            c = controls[key]
            assert c["chosen"] == control and c["checksum"] == r["checksum"] and c["eval_seed"] == r["eval_seed"]
            assert sum(int(c[k]) for k in ("setup_ns", "read_ns")) == int(c["total_ns"])
            assert c["run_order"] != r["run_order"]
            metadata_first[key] = int(r["run_order"]) < int(c["run_order"])
        result[key] = (r["checksum"], r["profile"], r["requested"], r["chosen"], r["index_bytes"])
    if control:
        for h in HORIZONS:
            assert metadata_first[0, h] != metadata_first[1, h]
    return result


def validate_heldout(exe, output, model):
    base = output / "fixed"
    subprocess.run([exe, "--source", "dense", "--rows", str(ROWS), "--seed", str(SEED), "--repeats", str(REPEATS),
                    "--horizons", ",".join(map(str, HORIZONS)), "--calibration-queries", "8",
                    "--output-dir", str(base)], check=True)
    profiles = load_frozen_model(model, expected_profiles=None)
    metadata_dir = output / "dense"
    args = (metadata_dir, base, profiles, f"uniform_dense_{ROWS}", ROWS, REPEATS, HORIZONS, "binary")
    matched = heldout_cells(*args, eval_seed=SEED)
    assert set(matched) == set(HORIZONS)
    table = metadata_dir / "metadata.csv"
    changed = records(table)
    changed[0]["eval_seed"] = "9050"  # Training seeds cannot be substituted for the held-out workload.
    with table.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(changed[0]))
        writer.writeheader()
        writer.writerows(changed)
    try:
        heldout_cells(*args, eval_seed=SEED)
    except ValueError as error:
        assert "held-out inputs or checksum differ" in str(error)
    else:
        raise AssertionError("accepted a different evaluation seed")


def compare_models(exe, output, legacy, paired, previous_choices, paired_choices):
    dest = output / "comparison"
    flags = command(exe, "dense", ROWS, paired, dest)
    subprocess.run([*flags, "--metadata-control", "binary", "--compare-metadata", str(legacy)], check=True)
    rows = records(dest / "comparison.csv")
    measured = {(int(r["repeat"]), int(r["queries"]), r["arm"]): r
                for r in records(dest / "candidates.csv")}
    assert len(measured) == REPEATS * len(HORIZONS) * 3
    groups = {}
    for row in rows:
        group = groups.setdefault((int(row["repeat"]), int(row["queries"])), {})
        assert row["policy"] not in group
        group[row["policy"]] = row
    assert len(rows) == REPEATS * len(HORIZONS) * 3
    for rep in range(REPEATS):
        for h in HORIZONS:
            group = groups[rep, h]
            paths_measured = [measured[rep, h, k] for k in ("binary", "pgm64", "sparse123")]
            assert {r["run_order"] for r in paths_measured} == {"0", "1", "2"}
            assert {r["checksum"] for r in paths_measured} == {group["fixed"]["checksum"]}
            assert set(group) == {"previous", "corrected", "fixed"}
            expected = {"previous": previous_choices[h], "corrected": paired_choices[h], "fixed": "binary"}
            assert len({r["checksum"] for r in group.values()}) == 1
            assert int(group["fixed"]["decision_ns"]) == 0
            paths = {}
            for policy, row in group.items():
                assert int(row["eval_seed"]) == SEED + 2 * rep + 1
                assert row["requested"] == row["chosen"] == expected[policy]
                times = tuple(int(row[k]) for k in ("setup_ns", "read_ns"))
                assert int(row["total_ns"]) == sum(times) + int(row["decision_ns"])
                path = (row["run_order"], *times)
                raw = measured[rep, h, row["chosen"]]
                assert all(row[k] == raw[k] for k in ("setup_ns", "read_ns", "index_bytes", "run_order"))
                assert paths.setdefault(row["chosen"], path) == path
            assert len({p[0] for p in paths.values()}) == len(paths)


def make_rank_model(path, n, count=12):
    # Relative to binary: PGM pays 40 ns to save 3 ns/query, sparse pays
    # 10 ns to save 1 ns/query. Deliberately underestimate PGM allocation.
    weights = []
    with path.open("w", encoding="ascii") as f:
        print("rank-v1", n, count, 0, file=f)
        for name in TARGETS:
            value = {"pgm64_setup": 40, "pgm64_seek": -3, "log_bytes": 0}.get(
                name, 10 if name.endswith("_setup") else -1)
            row = [value] + [0]*count
            if count > 3 and name == "pgm64_setup":
                row[6] = 1000  # over_1
            weights.append(row)
            print(name, *row, file=f)
    return weights, 0


def check_sweep(exe, output, model):
    dest = output / "sweep"
    cmd = command(exe, "dense", 1_000_000, model, dest)
    rank, basic = output/"rank.tsv", output/"basic.tsv"
    fits = {"rank": make_rank_model(rank, 1_000_000), "basic": make_rank_model(basic, 1_000_000, 3)}
    subprocess.run([*cmd, "--budget-sweep", "1", "--first-repeat", "2",
                    "--rank-model", rank, "--basic-model", basic], check=True)
    features = records(dest / "rank_features.csv")[0]
    assert tuple(features) == FEATURES and all(float(features[k]) == 0 for k in FEATURES[3:])
    picks = records(dest / "rank.csv")
    assert len(picks) == REPEATS * len(HORIZONS) * 6 * len(fits)
    for row in picks:
        cap, h = int(row["cap_bytes"]), int(row["queries"])
        expected = rank_predict(fits[row["policy"]], list(map(float, features.values())), h, cap,
                                "sparse" + row["stride"])
        assert row["requested"] == expected[0] and int(row["decision_ns"]) >= 0
        assert row["on_pgm_reject"] == ("sparse" + row["stride"] if expected[2] < 0 else "binary")
        assert all(math.isclose(float(row[k]), x) for k, x in
                   zip(("pgm_delta_ns", "sparse_delta_ns", "size_estimate"), expected[1:]))
    raw = records(dest / "candidates.csv")
    decisions = records(dest / "decisions.csv")
    assert len(decisions) == REPEATS * len(HORIZONS)
    assert {int(r["repeat"]) for r in decisions} == {2, 3}
    assert all(int(r["eval_seed"]) == SEED + 2 * int(r["repeat"]) + 1 for r in raw + decisions)
    sizes = {r["arm"]: int(r["index_bytes"]) for r in raw}
    # Dense data uses two segments, but the initial vector reservation is retained.
    assert sizes["pgm64"] >= (1_000_000 // 64**2) * 16
    expected = {"binary": 0, "pgm64": sizes["pgm64"]}
    for budget in (4096, 8192, 16384, 32768, 65536, sizes["pgm64"]):
        stride = -(-1_000_000 // (budget // 8))
        expected[f"sparse{stride}"] = -(-1_000_000 // stride) * 8
    assert sizes == expected
    assert len(raw) == len(expected) * len(decisions)
    for h in HORIZONS:
        by_repeat = []
        for rep in (2, 3):
            group = [r for r in raw if int(r["queries"]) == h and int(r["repeat"]) == rep]
            assert {r["arm"] for r in group} == set(expected)
            assert len({r["checksum"] for r in group}) == 1
            by_repeat.append([r["arm"] for r in sorted(group, key=lambda r: int(r["run_order"]))])
        assert by_repeat[0] == by_repeat[1][::-1]


def check_live_rank(exe, output):
    model = output/"live.tsv"
    make_rank_model(model, ROWS)
    checksums = {}
    for cap in (0, 8, 65536):
        dest = output / f"live-{cap}"
        cmd = [exe, "--source", "dense", "--rows", str(ROWS), "--seed", str(SEED), "--repeats", "1",
               "--horizons", "5,12,37", "--rank-model", model, "--budget-bytes", str(cap), "--output-dir", dest]
        subprocess.run(cmd, check=True)
        rows = records(dest / "rank_live.csv")
        assert len(rows) == 3 and not (dest / "candidates.csv").exists()
        for r in rows:
            h = int(r["queries"])
            sparse = f"sparse{-(-ROWS//(cap//8))}" if cap else "binary"
            requested = {5: "binary", 12: sparse, 37: "pgm64" if cap else "binary"}[h]
            assert r["requested"] == requested
            assert r["chosen"] == (sparse if cap == 8 and h == 37 else requested)
            assert r["on_pgm_reject"] == (sparse if h > 10 else "binary")
            assert int(r["index_bytes"]) <= cap
            assert int(r["total_ns"]) == sum(int(r[k]) for k in ("decision_ns", "setup_ns", "read_ns"))
            assert checksums.setdefault(h, r["checksum"]) == r["checksum"]
    model.write_text("rank-v1 1 12 0\n", encoding="ascii")
    invalid = output / "bad-rank"
    proc = subprocess.run([*cmd[:-1], invalid], capture_output=True)
    assert proc.returncode and not invalid.exists()


def check_rbs_rank(exe, output, metadata):
    # At five hits predicted savings equal the margin. At 19 hits RBS wins.
    model = output / "rank-rbs.tsv"
    make_rank_model(model, ROWS)
    base = model.read_text(encoding="ascii").replace("rank-v1", "rank-rbs-v2")
    extra = "".join(f"rbs{b}_setup 14 0 0 0\nrbs{b}_seek -4 0 0 0\nrbs{b}_mae 6 0\n"
                    for b in range(9, 15))
    model.write_text(base + extra, encoding="ascii")
    keys = [2] * 300 + [2**63 + i for i in range(ROWS - 600)] + [2**64 - 2] * 300
    source = output / "rbs-boundary.bin"
    source.write_bytes(struct.pack(f"<{ROWS+1}Q", ROWS, *keys))
    sums = {}
    for cap, bits in ((2047, 0), (2048, 9), (4095, 9), (4096, 10), (65536, 14)):
        dest = output / f"rbs-live-{cap}"
        cmd = [exe, "--source", source, "--center-unsigned", "1", "--rows", str(ROWS),
               "--rank-model", model, "--horizons", "5,19", "--repeats", "1", "--seed", str(SEED),
               "--budget-bytes", str(cap), "--output-dir", dest]
        subprocess.run(cmd, check=True)
        first, last = records(dest / "rank_live.csv")
        assert first["chosen"] == "binary" and not (dest / "candidates.csv").exists()
        if bits:
            assert last["requested"] == last["chosen"] == f"rbs{bits}"
            assert int(last["index_bytes"]) == 4 << bits <= cap
        else:
            assert not last["requested"].startswith("rbs")
        for r in (first, last):
            assert sums.setdefault(r["queries"], r["checksum"]) == r["checksum"]
    folder = output / "rbs-sweep"
    subprocess.run([*command(exe, source, ROWS, metadata, folder), "--rank-model", model,
                    "--budget-sweep", "1", "--center-unsigned", "1", "--batch-size", "8"], check=True)
    picks = records(folder / "rank.csv")
    assert {p["policy"] for p in picks} == {"rank", "rank_raw", "rank_base"}
    for p in picks:
        if p["cap_bytes"] != "4096" or p["queries"] != "5":
            continue
        assert p["requested"] == ("rbs10" if p["policy"] == "rank_raw" else "binary")
        assert p["on_pgm_reject"] == p["requested"]
        if p["policy"] == "rank":
            for scale in (1, 4, 16):
                gap = scale * 4
                pos = [(2*j+1)*(ROWS-gap)//512 for j in range(256)]
                prefixes = [(k - keys[0]) >> 54 for k in keys]
                expected = sum(prefixes[i] == prefixes[i+gap] for i in pos)/256
                assert float(p[f"collision_{scale}"]) == expected
    raw = records(folder / "candidates.csv")
    assert {r["arm"] for r in raw} >= {f"rbs{b}" for b in range(10, 15)}
    assert all(r["checksum"] == sums[r["queries"]] for r in raw
               if r["repeat"] == "0" and r["queries"] in sums)
    # Dense 1M retains at least 3904 bytes for PGM. Force it to win on
    # predicted cost even though the measured buffer exceeds the 2 KiB cap.
    # With the fitted margin, RBS ties Binary at 5, beats Sparse at 37.
    make_rank_model(model, 1_000_000)
    forced = model.read_text(encoding="ascii").replace("rank-v1", "rank-rbs-v2")
    forced = forced.replace("pgm64_setup 40 ", "pgm64_setup -1000 ")
    model.write_text(forced + extra, encoding="ascii")
    checksums = {}
    for policy in ("next", "binary"):
        dest = output / ("oversize-rbs-" + policy)
        flags = [] if policy == "next" else ["--rank-fallback", "binary"]
        subprocess.run([exe, "--source", "dense", "--rows", "1000000", "--seed", str(SEED),
                        "--rank-model", model, "--budget-bytes", "2048", "--horizons", "5,37",
                        "--batch-size", "8", "--repeats", "1", "--output-dir", dest, *flags], check=True)
        live = records(dest / "rank_live.csv")
        assert len(live) == 2
        for r in live:
            h = int(r["queries"])
            expected = "rbs9" if h == 37 and policy == "next" else "binary"
            assert r["requested"] == "pgm64" and r["chosen"] == r["on_pgm_reject"] == expected
            assert int(r["index_bytes"]) == (2048 if expected == "rbs9" else 0)
            assert int(r["batch_size"]) == 8 and int(r["statements"]) == -(-h // 8)
            assert int(r["total_ns"]) == sum(int(r[k]) for k in ("decision_ns", "setup_ns", "read_ns"))
            assert checksums.setdefault(h, r["checksum"]) == r["checksum"]
    bad = output / "invalid-rbs"
    model.write_text(base + extra.replace("rbs14_mae 6", "rbs14_mae -1"), encoding="ascii")
    assert subprocess.run([*cmd[:-1], bad], capture_output=True).returncode and not bad.exists()


def check_online(exe, output, metadata):
    # Adjusted lines relative to Binary are 5-n, 20-3n, and 60-5n.
    # Local break-even counts are 5, 10 and 30 (not cumulative).
    model = output / "online.tsv"
    with model.open("w", encoding="ascii") as f:
        print("rank-rbs-v2 1000000 12 0", file=f)
        for name in TARGETS:
            v = {"pgm64_setup": 60, "pgm64_seek": -5, "log_bytes": 0}.get(
                name, 5 if name.endswith("_setup") else -1)
            print(name, v, *([0]*12), file=f)
        for b in range(9, 15):
            print(f"rbs{b}_setup 15 0 0 0\nrbs{b}_seek -4 0 0 0\nrbs{b}_mae 5 1", file=f)

    def run(label, cap, batch, stops, mode="1"):
        dest = output / ("online-" + label)
        subprocess.run([exe, "--source", "dense", "--rows", "1000000", "--seed", str(SEED),
                        "--rank-model", model, "--rank-online", mode, "--budget-bytes", str(cap),
                        "--horizons", stops, "--batch-size", str(batch), "--repeats", "1",
                        "--output-dir", dest], check=True)
        result = records(dest / "rank_online.csv")
        for r in result:
            assert int(r["index_bytes"]) <= cap
            assert int(r["statements"]) == -(-int(r["queries"]) // batch)
            assert int(r["total_ns"]) == sum(int(r[k]) for k in ("decision_ns", "setup_ns", "read_ns"))
        for h in stops.split(","):
            at = [r for r in result if r["queries"] == h]
            assert len(at) == (3 if mode == "paired" else 1)
            assert len({r["checksum"] for r in at}) == 1
        return [r for r in result if r["policy"] == "online"], records(dest / "rank_switches.csv")

    def signature(events):
        return [(int(r["after"]), int(r["threshold"]), r["requested"], r["rejected"]) for r in events]

    scalar, trace = run("scalar", 4096, 1, "5,15,45,64")
    assert signature(trace) == [(5, 5, "sparse1954", "0"), (15, 10, "rbs10", "0"), (45, 30, "pgm64", "0")]
    assert [r["chosen"] for r in scalar] == ["binary", "sparse1954", "rbs10", "pgm64"]
    # By the first batch boundary two thresholds have passed. RBS saves
    # 8*3-20=4 ns, beating Sparse's 8*1-5=3 ns, so skip Sparse entirely.
    long, events = run("long", 4096, 8, "8,24,40,64,128", "paired")
    assert signature(events) == [(8, 5, "rbs10", "0"), (40, 30, "pgm64", "0")]
    short, early = run("short", 4096, 8, "40")
    assert signature(early) == signature(events)[:1]  # no setup after the final request
    assert short[0]["checksum"] == long[2]["checksum"] and short[0]["chosen"] == long[2]["chosen"]
    assert scalar[-1]["checksum"] == long[3]["checksum"]
    over, failed = run("oversize", 2048, 8, "8,24,40,64,128", "paired")
    assert signature(failed)[1:] == [(40, 30, "pgm64", "1"), (40, 30, "rbs9", "0")]
    assert (over[-1]["chosen"], over[-1]["switches"], over[-1]["rejects"]) == ("rbs9", "1", "1")
    assert int(over[-1]["setup_ns"]) >= sum(int(e["build_ns"]) for e in failed)
    zero, events = run("zero", 0, 8, "128")
    assert not events and zero[0]["chosen"] == "binary"
    assert zero[0]["checksum"] == over[-1]["checksum"] == long[-1]["checksum"]

    # V3 scores are Sparse 7-n, RBS 20-3n and PGM 70-4n at 4 KiB.
    # At n=7 both Sparse and RBS qualify. RBS saves more, so skip Sparse.
    v2 = model.read_text(encoding="ascii")
    errors = "pgm64_mae 10 1\n" + "".join(
        f"sparse{s}_mae {2 if s == 1954 else 1} 0\n" for s in STRIDES)
    v3 = v2.replace("rank-rbs-v2", "rank-rbs-v3").replace("rbs9_setup", errors + "rbs9_setup")
    model.write_text(v3, encoding="ascii")
    online, events = run("v3", 4096, 1, "7,49,77,78", "paired")
    assert signature(events) == [(7, 7, "rbs10", "0"), (77, 70, "pgm64", "0")]
    assert [r["chosen"] for r in online] == ["binary", "rbs10", "rbs10", "pgm64"]
    rows = records(output / "online-v3" / "rank_online.csv")
    assert [r["chosen"] for r in sorted(rows, key=lambda r: int(r["queries"])) if r["policy"] == "known"] == [
        "rbs10", "rbs10", "pgm64", "pgm64"]
    # Sparse3907 has a different MAE. At 2 KiB the PGM build on probe 87
    # overflows the cap. Restore RBS and do not retry PGM.
    over, events = run("v3-over", 2048, 1, "6,16,86,87,160", "paired")
    assert signature(events) == [(6, 6, "sparse3907", "0"), (16, 10, "rbs9", "0"),
                                 (86, 70, "pgm64", "1"), (86, 70, "rbs9", "0")]
    assert (over[-1]["chosen"], over[-1]["rejects"]) == ("rbs9", "1")
    rows = records(output / "online-v3-over" / "rank_online.csv")
    assert all((r["chosen"], r["rejects"]) == ("rbs9", "1") for r in rows
               if r["policy"] == "known" and int(r["queries"]) >= 86)
    folder = output / "sweep-v3"
    subprocess.run([*command(exe, "dense", 1_000_000, metadata, folder), "--budget-sweep", "1",
                    "--rank-model", model, "--batch-size", "8"], check=True)
    picks = records(folder / "rank.csv")
    for p in picks:
        h = int(p["queries"])
        if p["policy"] == "rank":
            assert float(p["pgm_margin_ns"]) == 10 + h
            assert float(p["rbs_margin_ns"]) == 5 + h
            if p["cap_bytes"] == "4096":
                assert float(p["sparse_margin_ns"]) == 2
                assert p["requested"] == p["on_pgm_reject"] == ("binary" if h == 5 else "rbs10")
        else:
            assert all(float(p[k + "_margin_ns"]) == 0 for k in ("pgm", "sparse", "rbs"))
            if p["policy"] == "rank_raw" and p["cap_bytes"] == "4096":
                assert p["requested"] == "rbs10"
    for field in ("pgm64_mae", "sparse1954_mae"):
        model.write_text(v3.replace(field + " ", field + " -1 "), encoding="ascii")
        dest = output / ("invalid-" + field)
        proc = subprocess.run([exe, "--source", "dense", "--rows", "1000000", "--rank-model", model,
                               "--horizons", "7", "--output-dir", dest], capture_output=True)
        assert proc.returncode and b"invalid error estimates" in proc.stderr and not dest.exists()


def check_size_models(exe, output):
    def block(n, winner):
        grid = strides_for(n)
        lines = [f"rank-rbs-v3 {n} 12 0", "strides " + " ".join(map(str, grid))]
        for target in targets_for(n):
            # Sparse costs 2 probes. RBS costs 8 probes at the calibration size.
            value = 0
            if target.startswith("sparse") and winner == "sparse":
                value = 2 if target.endswith("_setup") else -1
            lines.append(f"{target} {value}" + " 0"*12)
        lines.append("pgm64_mae 0 0")
        lines.extend(f"sparse{s}_mae 0 0" for s in grid)
        for b in range(9, 15):
            lines.append(f"rbs{b}_setup 7 0 0 0")
            lines.append(f"rbs{b}_seek {-1 if winner == 'rbs' else 0} 0 0 0")
            lines.append(f"rbs{b}_mae 1 0")
        return "\n".join(lines) + "\n"

    small, big = block(8192, "sparse"), block(32768, "rbs")
    bundle, scaled = output / "bundle.tsv", output / "scaled.tsv"
    bundle.write_text("rank-sizes-v1 2\n" + small + big, encoding="ascii")
    scaled.write_text("rank-sizes-v1 1\n" + big, encoding="ascii")
    flags = [exe, "--source", "dense", "--rank-model", bundle, "--rank-online", "paired",
             "--compare-rank", scaled, "--budget-bytes", "4096", "--horizons", "1,16", "--repeats", "1"]
    for n, arm, threshold in [(8192, "sparse16", 2), (16383, "sparse32", 2),
                              (16384, "rbs10", 4), (32768, "rbs10", 8)]:
        dest = output / f"size-{n}"
        subprocess.run([*flags, "--rows", str(n), "--output-dir", dest], check=True)
        event, = records(dest / "rank_switches.csv")
        assert (event["requested"], int(event["threshold"])) == (arm, threshold)
        other, = records(dest / "rank_reference_switches.csv")
        assert other["requested"] == "rbs10" and int(other["threshold"]) == math.ceil(n/4096)
        for h in ("1", "16"):
            rows = [r for r in records(dest / "rank_online.csv") if r["queries"] == h]
            assert {r["policy"] for r in rows} == {"online", "known", "reference", "rbs"}
            assert len({r["checksum"] for r in rows}) == 1 and max(int(r["index_bytes"]) for r in rows) <= 4096

    for i, text in enumerate((small, "rank-sizes-v1 2\n" + big + small,
                              "rank-sizes-v1 2\n" + small*2,
                              "rank-sizes-v1 1\n" + small.replace("strides 1 ", "strides 2 "))):
        bundle.write_text(text, encoding="ascii")
        dest = output / f"size-invalid-{i}"
        bad = subprocess.run([*flags, "--rows", "16384", "--output-dir", dest], capture_output=True)
        assert bad.returncode and not dest.exists()


def check_rank_features(exe, output, metadata):
    # 256 intervals of length 512. A jump at each boundary makes every
    # single-interval error >128. Two- and four-interval midpoints align.
    n = 256*512 + 1
    keys = output / "steps.bin"
    keys.write_bytes(struct.pack(f"<{n+1}Q", n, *(i // 512 * 10000 + i % 512 for i in range(n))))
    model = output / "steps.tsv"
    make_rank_model(model, n)
    dest = output / "step-costs"
    subprocess.run([*command(exe, keys, n, metadata, dest), "--rank-model", model,
                    "--budget-sweep", "1"], check=True)
    f, = records(dest / "rank_features.csv")
    assert math.isclose(float(f["p50_1"]), 256 - 512*256/10000)
    assert [float(f["over_" + w]) for w in ("1", "2", "4")] == [1, 0, 0]
    assert all(r["requested"].startswith("sparse") for r in records(dest / "rank.csv")
               if int(r["queries"]) == 37)


def check_rank_training():
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
        old, new = Path(tmp) / "legacy.csv", Path(tmp) / "new.csv"
        old.write_text("profile\n0\n", encoding="ascii")
        new.write_text("rows,profile\n100000,0\n", encoding="ascii")
        assert calibration_rows([old]) == 1_000_000 and calibration_rows([new]) == 100_000
        try:
            calibration_rows([old, new])
        except ValueError:
            pass
        else:
            raise AssertionError("mixed training sizes accepted")
    # Keep the same rounds for every width, even when individual minima differ.
    rounds = [(100-i, (i, -i)) for i in range(21)]
    assert paired_rounds(rounds, True) == [(i, -i) for i in range(20, 15, -1)]
    assert paired_rounds(rounds, False) == [v for _, v in rounds]
    examples = [((x, 0, 1), [x*x, -x, 2*x]) for x in range(12)]
    _, with_size = fit(examples, 3)
    _, without_size = fit([(x, y[:2]) for x, y in examples], 3, size_target=False)
    assert with_size["mae_ns"] == without_size["mae_ns"] and len(with_size["mae_ns"]) == 2


def check_regret():
    data = [((x, 0, 1), [10+2*x, 9-3*x]) for x in range(12)]
    fit = ridge(data, 3, 1e-7)
    assert all(math.isclose(x, y, abs_tol=1e-6) for x, y in zip(evaluate(fit, (4, 0, 1)), (18, -3)))
    assert list(controls(1_000_000, 3928))[0] == ("matched", 3928, "sparse2037")
    assert list(controls(1_000_000, 8816))[0] == ("matched", 8816, "sparse908")
    def trial(binary, pgm, sparse):
        return (dict(requested="pgm64", decision_ns=2),
                {"binary": dict(index_bytes=0, setup_ns=1, total_ns=binary),
                 "pgm64": dict(index_bytes=8816, setup_ns=5, total_ns=pgm),
                 "sparse977": dict(index_bytes=8192, setup_ns=1, total_ns=sparse)})

    trials = [trial(10, 8, 30), trial(50, 42, 10)]
    over = score_cell("sqlite", "example", 5, "8KiB", 8192, "sparse977", trials)
    row, times = over
    assert row["pgm64_ms"] == "" and row["oracle"] == "sparse" and row["chosen"] == "binary"
    assert times["estimator"] == [17, 57] and "pgm64" not in times
    assert math.isclose(row["regret_pct"], 85) and math.isclose(row["paired_oracle_ms"], 10/1e6)
    assert math.isclose(row["oracle_ms"], 20/1e6)
    other = score_cell("sqlite", "example", 19, "8KiB", 8192, "sparse977", [trial(10, 8, 40)] * 2)
    summary = aggregate([over, other])
    assert summary["best_fixed"] == "binary" and summary["pgm64_ms"] == ""
    assert math.isclose(summary["regret_pct"], 80) and math.isclose(summary["vs_fixed_pct"], 35)
    fit, times = score_cell("sqlite", "example", 5, "matched", 8816, "sparse977", trials)
    assert fit["chosen"] == "pgm64" and times["estimator"] == [10, 44]
    for backup, expected, totals in (("sparse977", "sparse", [37, 17]), ("rbs11", "rbs", [18, 18])):
        replay = [(dict(p, on_pgm_reject=backup),
                   dict(g, rbs11=dict(index_bytes=8192, setup_ns=3, total_ns=11))) for p, g in trials]
        row, times = score_cell("sqlite", "example", 5, "8KiB", 8192, "sparse977", replay)
        assert row["chosen"] == expected and row["fallback"] == 1
        assert times["estimator"] == totals


def check_holdout():
    def extract(keys, rows):
        blob = struct.pack(f"<{len(keys)+1}Q", len(keys), *keys)
        return sample(BytesIO(blob), len(keys), rows, hashlib.md5(blob).hexdigest())

    # Exercise more than one sample block and a short final block.
    blob, meta = extract(range(3 * 2051), 2051)
    assert struct.unpack("<2052Q", blob) == (2051, *range(0, 3 * 2051, 3))
    assert meta["stride"] == 3 and meta["distinct"] == 2051
    # Values above the signed limit retain order, gaps and duplicates.
    original = [3, 3, 7, 2**64 - 3]
    blob, meta = extract(original, len(original))
    assert list(struct.unpack("<5Q", blob)[1:]) == original
    assert meta["distinct"] == 3 and meta["above_default_limit"] == 1
    assert not validate_datasets({"datasets": DATASETS["original"]})
    for bad in (lambda: extract([0, 1, 2**64 - 1], 3),
                lambda: sample(BytesIO(struct.pack("<2Q", 1, 3)), 1, 1, "bad"),
                lambda: validate_datasets({"datasets": DATASETS["holdout"]})):
        try:
            bad()
        except ValueError:
            continue
        raise AssertionError("accepted invalid holdout")


def check_centered_sweep(exe, output, model):
    # The two boundary values map to INT64_MIN and INT64_MAX-1. Values
    # straddling the unsigned midpoint exercise lookups around signed zero.
    path = output / "unsigned.bin"
    dest = output / "centered"
    keys = [0, 1, 2**63 - 1, 2**63, 2**63, 2**63 + 1, 2**64 - 2]
    path.write_bytes(struct.pack("<8Q", len(keys), *keys))
    cmd = command(exe, path, len(keys), model, dest)
    subprocess.run([*cmd, "--center-unsigned", "1", "--budget-sweep", "1"], check=True)
    rows = records(dest / "candidates.csv")
    assert rows and all(int(row["n"]) == len(keys) for row in rows)
    assert {"binary", "pgm64"} <= {row["arm"] for row in rows}
    # Same signed boundary probes, duplicate probes/rows and short final batches.
    for size in (2, 8, 512):
        folder = output / f"centered-batch-{size}"
        batch = command(exe, path, len(keys), model, folder)
        subprocess.run([*batch, "--center-unsigned", "1", "--budget-sweep", "1",
                        "--batch-size", str(size)], check=True)
        packed = records(folder / "candidates.csv")
        assert len(packed) == len(rows)
        for old, new in zip(rows, packed):
            assert all(old[k] == new[k] for k in ("queries", "eval_seed", "checksum", "index_bytes", "arm", "run_order"))
            h = int(new["queries"])
            expected = sum((hi-lo+size-1)//size for lo, hi in zip((0, *HORIZONS), HORIZONS) if hi <= h)
            assert int(new["batch_size"]) == size and int(new["statements"]) == expected
    path.write_bytes(struct.pack("<2Q", 1, 2**64 - 1))
    cmd = command(exe, path, 1, model, output / "sentinel")
    bad = subprocess.run([*cmd, "--center-unsigned", "1"], capture_output=True)
    assert bad.returncode and b"PGM sentinel" in bad.stderr


def check_batch_duplicates(exe, output, model, source):
    dest = output / "batch-duplicates"
    cmd = command(exe, source, ROWS, model, dest)
    for invalid in ("0", "65537"):
        bad = subprocess.run([*cmd, "--budget-sweep", "1", "--batch-size", invalid], capture_output=True)
        assert bad.returncode and not dest.exists()
    # One key returns more than a DuckDB chunk. A SQL IN predicate would
    # incorrectly deduplicate the probes in this all-identical input.
    subprocess.run([*cmd, "--budget-sweep", "1", "--batch-size", "8"], check=True)
    rows = records(dest / "candidates.csv")
    expected = sum(10*i + 2 for i in range(ROWS))
    assert rows and all(int(r["checksum"]) == int(r["queries"]) * expected for r in rows)


def main():
    if not sys.argv[1:]:
        raise SystemExit("provide one or more reuse study executables")
    check_rank_training()
    check_regret()
    check_holdout()
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
        root = Path(tmp)
        # These coefficients are specified before evaluation; the engine never sees a winning-arm label.
        model = root / "fixed costs.tsv"
        model.write_text("dense 0 0 0 0 2 15 0.5 1000 1\n"
                         "repeated 1 0 0 1000 2 2000 2 0 1\n", encoding="utf-8")
        paired_model = root / "paired costs.tsv"
        # Compute the median after setup + H * unit. The six PGM scores at H=5
        # have middle values -5 and 8 (binary wins). At H=19 the median is -9.
        delta_pairs = [(-100, 5), (-108, 5), (10, 1), (15, 1), (5, -2), (18, -2)]
        terms = " ".join(f"{setup} {unit} 200 -6" for setup, unit in delta_pairs)
        paired_model.write_text(f"paired-v2 6\ndense 0 0 0 {terms}\n", encoding="utf-8")
        expensive_model = root / "sparse.tsv"
        expensive_model.write_text("oversize 0 0 0 1000 1 2000 1 0 1\n", encoding="utf-8")
        bad_model = root / "broken.tsv"
        bad_model.write_text("bad 0 0 0 0 1 -4 1 3 1\n", encoding="utf-8")
        duplicates = root / "repeated keys.bin"
        duplicates.write_bytes(struct.pack("<Q", ROWS) + struct.pack("<Q", 42) * ROWS)
        regular = {5: "binary", 19: "pgm64", 37: "pgm64"}
        sparse = dict.fromkeys(HORIZONS, "sparse123")
        fallback = dict.fromkeys(HORIZONS, "binary")
        reference = None
        for i, exe in enumerate(sys.argv[1:]):
            output = root / f"engine-{i}"
            output.mkdir()
            results = [run_case(exe, output, "dense", ROWS, model, "dense", regular, regular, control="binary"),
                       run_case(exe, output, duplicates, ROWS, model, "repeated", sparse, sparse, 1, "sparse123"),
                       run_case(exe, output, "dense", 123 * 8192 + 1, expensive_model, "oversize", sparse, fallback)]
            assert reference is None or reference == results
            reference = results
            validate_heldout(exe, output, model)
            other = output / "paired"
            other.mkdir()
            paired_choices = {5: "binary", 19: "pgm64", 37: "sparse123"}
            run_case(exe, other, "dense", ROWS, paired_model, "dense", paired_choices, paired_choices, control="binary")
            validate_heldout(exe, other, paired_model)
            compare_models(exe, output, model, paired_model, regular, paired_choices)
            check_sweep(exe, output, paired_model)
            check_centered_sweep(exe, output, paired_model)
            check_batch_duplicates(exe, output, paired_model, duplicates)
            check_live_rank(exe, output)
            check_rbs_rank(exe, output, paired_model)
            check_online(exe, output, paired_model)
            check_size_models(exe, output)
            check_rank_features(exe, output, paired_model)
            invalid = output / "invalid"
            proc = subprocess.run(command(exe, "dense", 20, bad_model, invalid), capture_output=True)
            assert proc.returncode and b"invalid metadata cost" in proc.stderr and not invalid.exists()
            invalid = output / "over-budget-control"
            flags = command(exe, "dense", 123 * 8192 + 1, expensive_model, invalid)
            proc = subprocess.run(flags + ["--metadata-control", "sparse123"], capture_output=True)
            assert proc.returncode and b"fixed metadata control exceeds index budget" in proc.stderr
            assert not invalid.exists()
    print("Verified gap/duplicate profiles, cost crossovers, budget fallback and matching held-out checksums.")


if __name__ == "__main__":
    main()
