# PGM-index as a SQLite virtual table

This project tests a practical question: can a compact learned index reduce the
memory used by a SQLite secondary index without making reads unacceptably slow?
It embeds several lookup strategies behind the same SQLite virtual-table
interface so their results can be compared in a real query engine.

The project is deliberately read-only, in-memory, and static. The virtual table
has no `xUpdate` callback; it does not implement inserts, updates, deletes,
WAL, persistence, crash recovery, or transaction/write support. Data and
indexes are rebuilt from source files when a process starts.

See [result.md](result.md) for the SQLite measurements and their interpretation.
The original report measures occupied PGM elements. The memory budget experiments
measure retained buffer capacity.

[Additional studies](STUDIES.md) cover SQLite, DuckDB and PostgreSQL,
including [online index selection](STUDIES.md#switching-without-a-known-lookup-count),
[experiments across snapshot sizes](STUDIES.md#online-selection-across-snapshot-sizes)
and [held-out OpenStreetMap lookups](STUDIES.md#choosing-an-index-on-held-out-openstreetmap-ways).

## Implemented layouts

| Setup | Implementation | Role |
| --- | --- | --- |
| 0 | Virtual table with direct arithmetic for `key[i] = i + 42` | Interface-cost floor on dense synthetic keys |
| 1 | Virtual table with `std::lower_bound` over sorted keys | Binary-search baseline |
| 2 | Virtual table with a bulk-loaded STX in-memory B+tree | Alternative tree strategy behind the same interface |
| 3 | Virtual table with static `pgm::PGMIndex<int64_t, ε, 4, float>` | PGM-index under test; ε = 16, 64, 256, 1024 |
| 4 | Ordinary SQLite table with a secondary B-tree index | Native SQLite reference |

For setups 0–3, `xFilter`/`xNext`/`xEof`/`xColumn` use the same virtual-table
plumbing and dispatch lookup operations through a swappable strategy. The
module's null `xUpdate` callback makes SQLite reject writes.

## Build and run

The following clean-checkout instructions target Ubuntu and use the system
package names available there. Requirements include Git, curl, unzip, zstd,
Python 3 with `venv`, CMake, and a C++17 compiler.

```sh
git clone https://github.com/leflon/pgm-sqlite-cs560.git
cd pgm-sqlite-cs560
sudo apt update
sudo apt install build-essential cmake git curl unzip zstd python3 python3-venv

./scripts/setup_deps.sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
./scripts/download_data.sh
python3 scripts/prepare_osm.py data/district-of-columbia-latest.osm.pbf
./scripts/run_experiments.sh
```

`setup_deps.sh` fetches the pinned SQLite amalgamation and source dependencies;
it falls back between the official SQLite download hosts. `download_data.sh`
downloads the SOSD Facebook and Wikipedia key sets, generates the dense
synthetic set using the pinned SOSD generator, and downloads a Washington,
D.C. Geofabrik extract. Reserve several GiB for inputs and generated query
traces.

The experiment runner configures and builds with CMake before running the
suite. To build without running experiments:

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --parallel
```

For a quick wiring and correctness smoke test (not a substitute for the full
workload):

```sh
./build/pgm_sqlite_bench --quick --dataset dense --n 20000 \
  --output-dir results/smoke
```

## Running experiments

The full suite runs point and range workloads, correctness checks, the
epsilon sweep, cache-size sweep, and applied datasets:

```sh
./scripts/run_experiments.sh
```

Each run writes to a new `results/experiment_<tag>/` directory. Set `RUN_TAG`
to choose a readable suffix or `RESULTS_ROOT` to choose a directory explicitly.
The runner writes per-run summaries and a generated `report.md` under that
directory; the report plots are under `plots/`. This generated report is
separate from the cross-platform project summary in `result.md`.

Query counts and cache sizes can be reduced for a smaller run:

```sh
POINT_QUERIES=100000 RANGE_QUERIES=1000 \
RUN_TAG="small_example" \
RESULTS_ROOT="results/experiment_small" \
CACHE_SIZES="100000 500000 1000000 5000000" \
  ./scripts/run_experiments.sh
```

The benchmark can also be run individually:

```sh
./build/pgm_sqlite_bench --dataset sosd \
  --sosd-path data/fb_200M_uint64 --n 1000000 \
  --output-dir results/fb_1m
./build/pgm_sqlite_bench --dataset wiki \
  --sosd-path data/wiki_ts_200M_uint64 --n 1000000 \
  --output-dir results/wiki_1m
./build/pgm_sqlite_bench --dataset osm \
  --osm-path data/osm_dc_nodes.bin \
  --route-path data/osm_dc_routes.bin --n 0 \
  --point-queries 100000 --range-queries 10000 \
  --output-dir results/osm_dc
```

To run only the cache-focused B+tree/PGM pair:

```sh
./build/pgm_sqlite_bench --dataset sosd \
  --sosd-path data/fb_200M_uint64 --n 10000000 \
  --cache-only --output-dir results/cache_10m
```

To regenerate a per-run report from saved result directories:

```sh
RESULTS_ROOT="results/experiment_<tag>"
python3 scripts/make_report.py --results-root "$RESULTS_ROOT" \
  --output "$RESULTS_ROOT/report.md" \
  --plots-dir "$RESULTS_ROOT/plots"
```

## Result files and reproducibility

Each benchmark output directory contains `summary.csv`,
`correctness.csv`, `readonly.csv`, `amdahl.csv`, `metadata.json`, and
setup-specific `*_stats.json` files. OSM runs also include route and
range-query traces. CSVs begin with a `# machine:` metadata comment, which
scripts should skip when parsing them.

Full per-query latency traces are written under `raw/`. Those files are
gitignored because they can be large; keep or transfer them separately if
you need to retain the complete per-query distributions. The compact
summaries and the cross-platform interpretation are documented in
[result.md](result.md).

SOSD sampling with `--n` takes evenly spaced ranks across the source file,
not a low-key prefix. The data source, actual row count, machine details,
SQLite version, and query counts are recorded with each run. The dense
generator's exact key sequence is defined by the pinned
`third_party/SOSD/gen_uniform.py`.
