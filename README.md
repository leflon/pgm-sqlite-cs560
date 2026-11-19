# PGM-index as a SQLite virtual table

This is a read-only, in-memory benchmark for the question:

> Does PGM-index's index-space advantage survive integration behind SQLite's
> virtual-table interface, and what read-latency change comes with it?

The project is deliberately static. The virtual table has no `xUpdate`
callback. It does not implement inserts, updates, deletes, WAL, persistence,
crash recovery, or transaction/write support. Data is rebuilt from SOSD or OSM
source files when a process starts. Native SQLite fixture loading is benchmark
setup; all timed workloads issue only `SELECT`s.

## Implemented layouts

| Setup | Implementation | Purpose |
| --- | --- | --- |
| 0 | Virtual table + direct arithmetic for `key[i] = i + 42` | Interface floor, dense synthetic dataset only |
| 1 | Virtual table + `std::lower_bound` over sorted keys | Binary-search baseline |
| 2 | Virtual table + bulk-loaded STX in-memory B+tree | B-tree-family comparison behind the same module |
| 3 | Virtual table + static `pgm::PGMIndex<int64_t, ε, 4, float>` | PGM subject; ε = 16, 64, 256, 1024 |
| 4 | Ordinary SQLite table + secondary B-tree index | Native SQLite end-to-end reference |

The same `xFilter`/`xNext`/`xEof`/`xColumn` implementation operates through the
strategy interface for setups 0–3. `xBestIndex` accepts equality and inclusive
and exclusive key bounds. The module's `xUpdate` slot is null; the benchmark
verifies that SQLite rejects an attempted update and that the change counter
does not move.

**Setup 2 is STX B+tree, not SQLite's private internal B-tree implementation.**
It matches the native index's B-tree family and bulk-loads the same key-to-row
mapping, but its node layout and search implementation differ. Consequently,
Setup 2 vs Setup 4 is a practical B-tree-family comparison, not a mathematically
pure "interface-only" delta. Do not describe it as an exact isolation.

## Clean checkout: build and run

A fresh clone contains the project code and this report, but not the external
libraries, datasets, build output, or full per-query latency files. The setup
scripts fetch the pinned source dependencies and reproducible input datasets.

The Linux instructions below use Ubuntu package names. You need Git, curl,
unzip, zstd, Python 3 with `venv`, CMake, and a C++17 compiler. `perf` is
optional; LLC counters require Linux support and sufficient permissions.

- SQLite amalgamation 3.46.1, compiled from source with virtual-table support
  and `SQLITE_ENABLE_DBSTAT_VTAB`.
- PGM-index static/header-only implementation.
- SOSD source, including its `gen_uniform.py` generator and STX B+tree.

Clone the repository, install system tools, then run the following commands
from the repository root:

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

The experiment runner configures and builds the project with CMake before
running the benchmark suite. Dependency and data setup are separate so you can
inspect or skip them when those files are already present. To build without
running the full suite, use `cmake -S . -B build -DCMAKE_BUILD_TYPE=Release`
followed by `cmake --build build --parallel`.

`download_data.sh` fetches the SOSD `fb_200M_uint64` and
`wiki_ts_200M_uint64` data files, the SOSD dense/uniform synthetic file, and a
single Washington, D.C. Geofabrik OSM extract. SOSD compressed archives are
MD5-checked before decompression. The dense generator's exact construction is
in the pinned `third_party/SOSD/gen_uniform.py`: `np.arange(42, N + 42,
dtype=uint64)` for the dense case. The random seed is 42; dense generation
doesn't consume random draws.

The OSM preprocessor writes sorted `(node_id, lat, lon)` records and a route
workload from real way-reference streams. It uses NumPy and a small
dependency-free PBF/protobuf parser. `data/osm_download.txt` records when the
Geofabrik `latest` URL was retrieved; the URL resolves to a dated extract and
can change later.

The full default run is intentionally substantial: it performs 1,000,000
point queries and 10,000 range queries per applicable setup, with cache sweeps
up to 100M keys. Reserve several GiB for downloaded inputs and additional
space for results. In the recorded run the ignored per-query latency CSVs
alone occupied about 3.5 GiB. Memory pressure and run time depend on the host;
the harness records its actual hardware and dataset sizes rather than assuming
a fixed machine.

### SOSD data size and sampling

The harness supports all source keys, or evenly spaced rank samples from the
entire SOSD file using `--n`. Sampling reads the source sequentially and keeps
every stride-th key; it does not take only a low-key prefix. The source path,
actual row count, machine, and query counts are recorded in the result files.
The five `fb_200M_uint64` unsigned values at or above `INT64_MAX` are dropped:
SQLite `INTEGER` is signed and PGM-index reserves the maximum key as a
sentinel. This filter is explicit in `src/dataset.cpp`.

## Reproduce benchmarks

The full experiment runner uses 1,000,000 point lookups, 10,000 range queries,
and 10,000 point plus 10,000 range correctness checks against linear scans on
a 100K-key subset:

```sh
./scripts/run_experiments.sh
```

By default the runner executes:

1. Dense synthetic floor/binary/B-tree/PGM/native comparisons, with the four
   requested epsilon values.
2. SOSD Facebook-key comparisons with rank-sampled keys.
3. SOSD Wikipedia timestamp reads/ranges as a second applied time-series
   workload (payloads are generated row ordinals because SOSD supplies keys).
4. Setup 2/Setup 3 ε=64 cache sweeps at 100K, 500K, 1M, 5M, 10M, 25M, 50M,
   and 100M keys (a resource-intensive upper sweep point; reduce it if the
   available memory is insufficient).
5. OSM comparisons and route-shaped clustered node lookups plus contiguous
   node-ID ranges.

Each run gets a new results directory named
`results/experiment_<UTC timestamp>/`; the runner prints the chosen path.
This keeps new measurements separate from the checked-in example results and
avoids combining runs from different hosts. Set `RUN_TAG` to choose a readable
suffix, or set `RESULTS_ROOT` to an explicit path. By default the top-level
`REPORT.md` is rewritten; set `REPORT_OUTPUT` to keep a separate report for
each run. The report generator aggregates result directories directly beneath
the selected results root and rejects mixed machine or dependency metadata.

Each benchmark invocation writes to the directory named by `--output-dir`.
Query counts and cache-sweep sizes can be reduced for a constrained host. For
example:

```sh
POINT_QUERIES=100000 RANGE_QUERIES=1000 \
RUN_TAG="small_example" \
RESULTS_ROOT="results/experiment_small" \
REPORT_OUTPUT="reports/experiment_small.md" \
CACHE_SIZES="100000 500000 1000000 5000000" \
  ./scripts/run_experiments.sh
```

The runner prints the actual results path when it starts. To regenerate a
report later, use that path (replace the example below with the printed one):

```sh
RESULTS_ROOT="results/experiment_YYYYMMDDTHHMMSSZ"
python3 scripts/make_report.py --results-root "$RESULTS_ROOT" \
  --output reports/experiment.md --plots-dir "$RESULTS_ROOT/plots"
```

If you deliberately reuse an existing results root, the benchmark replaces
files with the same names. Review or remove any existing `run_notes.md` first
so old run-specific observations are not carried into the new report.

For a quick wiring/correctness smoke test that does **not** satisfy the
full-workload success criteria:

```sh
./build/pgm_sqlite_bench --quick --dataset dense --n 20000 \
  --output-dir results/smoke
```

The benchmark can also be run individually:

```sh
./build/pgm_sqlite_bench --dataset sosd --sosd-path data/fb_200M_uint64 \
  --n 1000000 --output-dir results/fb_1m
./build/pgm_sqlite_bench --dataset wiki --sosd-path data/wiki_ts_200M_uint64 \
  --n 1000000 --output-dir results/wiki_1m
./build/pgm_sqlite_bench --dataset osm --osm-path data/osm_dc_nodes.bin \
  --route-path data/osm_dc_routes.bin --n 0 --point-queries 100000 \
  --range-queries 10000 --output-dir results/osm_dc
```

To run only the cache-focused pair (Setup 2 and Setup 3 ε=64):

```sh
./build/pgm_sqlite_bench --dataset sosd --sosd-path data/fb_200M_uint64 \
  --n 10000000 --cache-only --output-dir results/cache_10m
```

`scripts/make_report.py` reads result directories, creates the epsilon and
cache-crossover plots, and writes a Markdown report:

```sh
python3 scripts/make_report.py --results-root results/experiment_YYYYMMDDTHHMMSSZ \
  --output REPORT.md \
  --plots-dir results/experiment_YYYYMMDDTHHMMSSZ/plots
```

## Result files

Each output directory contains:

- `summary.csv`: setup, epsilon, point/range p50/p95/p99 and means, index and
  total footprint, segment counts/size, build time, and `dbstat` native page
  sizes.
- `raw/query_latencies.csv`: one row for each timed query, with keys/range
  bounds, requested width, latency, and checksum.
- `correctness.csv`: validation count and PASS status per setup.
- `readonly.csv`: SQLite error code/message for rejected virtual-table writes
  and before/after `sqlite3_total_changes`.
- `amdahl.csv`: measured native mean and `SELECT ?` baseline, the resulting
  Amdahl proxy, ceiling, and PGM-e64 comparison.
- `metadata.json`: complete detected machine, cache, RAM, OS, SQLite and run
  settings.
- `*_stats.json`: detailed PGM segment/index size information.
- OSM runs additionally write per-query route and region/range CSV files.
- Optional `run_notes.md`: run-specific context (for example, observed host
  pressure) included by the report generator without hardcoding it in code.

CSV files begin with a `# machine:` comment line. Consumers can skip comment
lines (for example, Python `csv` processing should filter lines beginning
with `#`). Native page sizes come from SQLite `dbstat`, not estimates. PGM
bytes come from `PGMIndex::size_in_bytes()`, which counts segment storage
across levels and level-offset storage. The PGM total-footprint denominator
uses the logical in-memory key/value arrays plus the measured PGM index; native
total footprint uses actual table and secondary-index pages. The two
representations have different overhead, so their totals are reported with
that measurement distinction.

The per-query files under `results/**/raw/` are deliberately
gitignored because they can be large. They remain in the local results tree
after a run and should be handed off through an artifact store or another
large-file channel when needed. The summaries, metadata, correctness logs,
plots, and smaller OSM route/range traces are kept in Git. To recreate ignored
latency CSVs, rerun the benchmark that writes to the corresponding output
directory.

The Amdahl estimate is explicitly a proxy: SQLite has no portable built-in
timer that splits a query into index-search and VDBE/planning phases. The
benchmark subtracts a `SELECT ?` execution baseline from native indexed-query
time. A speedup above the resulting ceiling is marked for investigation, not
silently treated as success.

## Platform and limitations

The benchmark detects CPU counts, cache sizes, RAM, OS, SQLite version, and
whether Linux `perf` counters are available at runtime. The L3 field reports
the detected L3 size (zero when none is exposed); cache analysis uses the
detected effective last-level/shared cache threshold and records its source.
Unknown hardware values are not replaced with assumed machine specifications.

Direct LLC miss counters require Linux `perf` support and suitable permissions.
Other platforms still produce latency measurements, but the report labels the
counter limitation rather than inferring cache misses from latency.

The OSM case study uses a Washington, D.C. Geofabrik extract. No brief for a
second applied domain was included, so the runner uses SOSD Wikipedia
timestamps as an explicitly labeled time-series proxy.
