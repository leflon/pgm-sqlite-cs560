# PGM-index in SQLite and DuckDB

This is a read-only, in-memory benchmark for the question:

> Does PGM-index's index-space advantage survive integration behind SQLite's
> virtual-table interface, and what read-latency change comes with it?

The DuckDB study runs the same sorted data and lookup traces through an embedded table function. [Select an engine](#select-sqlite-or-duckdb)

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

The index selection study also exposes `pgm_vtab(sparse, stride, source)`.
It stores the largest key in each fixed-size block and uses two binary searches
to locate the first matching row, including duplicates that span blocks.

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

## Select SQLite or DuckDB

After installing the source dependencies with `./scripts/setup_deps.sh`, select an engine at run time.
These commands run the same mixed session against the same generated keys:

```sh
python3 scripts/run_study.py --engine sqlite cost --source skew --n 100000 --calibration-session 200,16 --session 1000,20 --repeats 3
python3 scripts/run_study.py --engine duckdb cost --source skew --n 100000 --calibration-session 200,16 --session 1000,20 --repeats 3
```

The launcher builds the selected executable on first use in `build/study-<engine>/`. Use `--build-dir` for an existing CMake build. Rebuild it with `cmake --build` after editing C++ sources. Results go to `results/compare/<engine>/`. Set `--results-root PATH` to retain a new pair of runs, or `--output-dir PATH` to set an exact output directory. The shell entry point also accepts `--engine`. With no arguments, `./scripts/run_experiments.sh` runs the original SQLite experiment suite.

### Run the paired comparison

After preparing the Facebook, Wikipedia and Washington DC OSM inputs, this command builds both engines in one Release build and runs them sequentially with the same inputs, seeds and candidate order.

```sh
python3 scripts/run_paired_study.py --build-dir build/engines --profile-build-dir build/paired-seeks --results-root results/paired-study
```

| Question | Input and held-out workload | Repeats per engine |
| --- | --- | --- |
| When does lookup volume repay index construction? | 1M Facebook or Wikipedia keys, 1K / 10K / 100K / 400K point queries | 7 |
| Which strategy wins on range lookups? | 1M Facebook keys, 20 or 200 range queries | 3 |
| Which strategy wins on a mixed session? | 1M Facebook keys, 1K point + 20 range or 10K point + 200 range queries | 3 |
| How does PGM compare with B+tree and a native index? | 1M Facebook or Wikipedia keys, 1K point + 20 range queries with binary, PGM ε=64, STX B+tree and a native secondary index | 3 |
| Does testing candidates pay off on real coordinates? | OSM, 500 or 20K references in way or shuffled order, 120 calibration references, 64 KiB index budget | 3 |
| Does a faster lower-bound seek carry through to SQL execution? | 1M Facebook or Wikipedia keys, 10K point queries with both seek and SQL execution time recorded in a separate build | 4 |

The `cost --shared-candidates` option selects binary search, PGM ε=64 and sparse index before shuffling the candidates. The paired study uses sparse stride 123 for cost and derives the trace stride from the byte budget. Within each repeat, range-only and mixed sessions use the same range bounds at each size. Cost totals include index construction, SQL preparation and fetching results. The OSM comparison charges candidate calibration to the selection policy.

In the `cost --reference-candidates` study both engines load the sorted native table before timing. The session includes secondary index construction. The native comparison uses SQLite's B-tree and DuckDB's ART.

Raw CSVs reside in `{facebook,wikipedia,range,mixed}/<engine>/`, `reference/<dataset>/<engine>/` and `osm/<order>-<queries>/<engine>/` under the result directory. The launcher validates the comparison before publishing the directory. Choose a fresh `--results-root` for another run. An interrupted run retains its partial CSVs in the sibling `.partial` directory.

The separate profile build enables `PGM_PROFILE_SEEKS`. Its CSVs go in `seek/<dataset>/<engine>/`. The main sessions keep the per-seek timer off. Omit `--profile-build-dir` to skip the diagnostic on both engines. The validated summaries are `cost_summary.csv` for the SQL sessions and `trace_summary.csv` for the OSM selection policy. Wins in those files compare observations from the same repeat.

| Mode | SQLite | DuckDB |
| --- | --- | --- |
| `cost` | Binary, sparse and PGM session costs | Same strategies and two native table controls |
| `trace` | Held-out OSM way lookups | Same way split, coordinate checks and selection costs |
| `planner` | Range-cardinality and join study | SQLite-specific experiment |

DuckDB v1.4.3 runs in process with one worker. A C++ table function accepts equality and conjunctive range predicates on a BIGINT key, seeks to the lower bound with the selected strategy, and returns matching rows in chunks. Each session builds its index once. The runner checks that every benchmark lookup used a bounded seek. Both engines use the same workload generator, shuffle, checksum and CSV schema. Use the same compiler and standard library for paired runs so seeded random distributions match.

In DuckDB's `cost_sessions.csv`, `native_zonemap` uses a sorted native table with automatic zonemaps. `native_art` adds an ART index to the same layout. Native table loading happens before timing. ART construction and statement preparation count toward the session total. DuckDB chooses the scan plan for each query. Native rows leave `index_bytes` empty because the engine manages their buffers. `scripts/index_cost.py` applies byte budgets to binary, sparse and PGM, whose auxiliary sizes are measured directly.

For an explicit CMake build, `PGM_BUILD_SQLITE` defaults to `ON` and `PGM_BUILD_DUCKDB` to `OFF`:

```sh
cmake -S . -B build/engines -DCMAKE_BUILD_TYPE=Release -DPGM_BUILD_DUCKDB=ON
cmake --build build/engines --config Release --target pgm_index_study pgm_duckdb_bench
```

Set `-DPGM_BUILD_SQLITE=OFF` for a DuckDB-only build. Enabling DuckDB downloads the version-pinned SDK and verifies its SHA-256 digest. For offline builds pass `-DPGM_DUCKDB_ROOT=/path/to/extracted/sdk`. The prebuilt SDK uses the platform C++ ABI. On Windows x64 use a Release ClangCL toolchain with the MSVC standard library and compiler-rt 128-bit builtins for PGM.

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
single Washington, D.C. Geofabrik OSM extract. The download script verifies the
MD5 of each decompressed SOSD file before publishing it. The dense generator's exact construction is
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

## Index selection and join planning experiments

Build the study with the same pinned dependencies as the main benchmark. The
study defaults to a reproducible skewed integer dataset. Use `--source dense`,
a SOSD binary path, or `osm:PATH` to select another input. For SOSD files,
`--n` uses the main benchmark's rank sampling.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --parallel --target pgm_index_study pgm_vtab_ext sqlite3_shell
ctest --test-dir build --output-on-failure

./build/pgm_index_study cost --source data/fb_200M_uint64 --n 1000000 --sparse-stride 0 \
  --session 10000,0 --session 100000,0 --session 250000,0 --session 400000,0 \
  --session 600000,0 --session 1000000,0 \
  --session 9900,100 --repeats 7 --seed 560 --output-dir results/study/fb
python3 scripts/index_cost.py results/study/fb/cost_sessions.csv \
  --budget-bytes 4096 --queries 1000000
python3 scripts/index_cost.py results/study/fb/cost_sessions.csv \
  --budget-bytes 4096 --queries 10000 --range-share 0.01
./build/pgm_index_study planner --source data/fb_200M_uint64 --n 1000000 \
  --repeats 11 --seed 560 --output-dir results/study/fb
```

### Choosing a search strategy

`index_cost.py` selects among binary search, the measured PGM epsilon values,
and measured sparse indexes. The `cost` study defaults to one sparse high key
per 256 rows. Use `--sparse-stride N` to change the stride, or
`--sparse-stride 0` to reproduce the original five-candidate experiment.
It filters on additional index bytes, then minimizes setup time plus the
number of point and range queries multiplied by their respective mean costs.
Ties favor the smaller index. The break-even column gives the integer query
counts at which a candidate costs at most as much as binary at the specified
mix. The script also accepts an existing benchmark `summary.csv`, with optional
adjacent `metadata.json` for exact query counts. Those historical profiles use
index build time and SQL stepping time under the original benchmark's timing rules.

In a new study, each `--session POINTS,RANGES` shares one calibration. Each
repeat calibrates 20,000 points and 256 ranges on the same input distribution
as the original benchmark. Held-out query seeds are disjoint from the
calibration seeds. Each candidate starts with a fresh connection and gets the same queries,
their execution order is shuffled, and result checksums must agree.
The session timer begins before virtual-table creation, includes index construction,
statement preparation, binding and consuming all rows, and ends after the final query.
Loading the common sorted arrays and generating queries happen beforehand.
The selector takes the median calibration coefficients across repeats. It
reports the observed median and the cost of its choice relative to the fastest
eligible candidate whenever the requested mix matches a held-out session.

### Estimating rows for the SQLite planner

The optional fifth module argument selects `fixed`, `histogram`, or `pgm`.
For example, `CREATE VIRTUAL TABLE v USING pgm_vtab(pgm,64,'dense:100000',0,pgm)`
uses the PGM model's rank predictions during planning. Omitting the estimator
selects the original cost model. The experimental modes use the same
cost formula, adding a seek charge to the estimated number of rows. Fixed uses 100
for ranges, capped at the table size. Histogram linearly interpolates between
up to 64 equally spaced rank samples. PGM subtracts the predicted ranks of the
two range boundaries. SQLite receives a minimum estimate of one row. An
unavailable or non-integer bound uses the fixed estimate. The PGM rank estimate
requires a PGM search strategy and the opt-in modes require SQLite 3.38 or newer.

The planner study keeps the physical search strategy at PGM ε=64. It joins to an
analyzed SQLite table containing sampled keys, tries three widths at three
positions, and checks each join count against the sorted dataset. `planner.csv`
records the range-only estimate, actual range cardinality, actual join result,
the join's `EXPLAIN QUERY PLAN`, prepare time, execution time and their sum.
At each repeat the estimators and range cases run in shuffled order.

### Measurements on the Windows study host

The Release build used SQLite 3.46.1 and Clang 18.1.6 on a Windows x64 AMD
Ryzen 9 9900X. Both datasets contained one million evenly rank-sampled keys
from their verified 200M-key SOSD files. The Wikipedia source here is
`wiki_ts_200M_uint64`; the earlier M1 report used `wiki_ts_5M_uint64`.

For each dataset the original five-candidate cost experiment used the seven workloads in the command
above, seven repeats, and two independent base seeds (560 and 2026). A match
means the selector picked the eligible candidate with the lowest held-out
median session time. The same recordings support each memory budget.

| Additional index budget | Matches across 28 dataset/workload/seed combinations |
| --- | ---: |
| 512 B | 27 |
| 4 KiB | 28 |
| 64 KiB | 28 |

With a 4 KiB budget, the estimated Facebook point-query break-even for PGM
ε=64 was 263,999 queries with seed 560 and 288,936 with seed 2026. The fastest
choice changed between the measured 250K and 400K sessions for both seeds.
At 1M queries, seed 560 gave 245.79 ms for binary and 220.14 ms for PGM;
seed 2026 gave 244.25 ms and 221.68 ms respectively. On Wikipedia the
7,360-byte ε=64 model exceeded this budget and binary won all seven workloads
for both seeds. At 512 B the selector missed the Facebook 600K point session
for seed 560 by 1.92 ms. An earlier five-workload Facebook pilot estimated a
515K break-even and missed at 400K, illustrating the sensitivity to calibration.

For the planner experiment, each dataset used nine literal ranges and eleven
repeats with seed 560. All 594 join results matched independently counted
source rows. The table shows mean absolute cardinality error across the three
starting positions, followed by the median wall time to prepare and execute
the join across positions and repeats.

| Dataset and actual range size | Fixed error (rows) | Histogram error | PGM error | Fixed / histogram / PGM time (µs) |
| --- | ---: | ---: | ---: | ---: |
| Facebook, 10 | 90 | 4.7 | 4.0 | 2.6 / 3.2 / 3.2 |
| Facebook, 10,000 | 9,900 | 50.0 | 23.0 | 3.9 / 4.2 / 4.2 |
| Facebook, 500,000 | 499,900 | 35.3 | 45.3 | 79.1 / 82.3 / 81.6 |
| Wikipedia, 10 | 90 | 3.0 | 3.0 | 2.4 / 3.1 / 3.1 |
| Wikipedia, 10,000 | 9,900 | 37.3 | 53.3 | 3.9 / 4.1 / 4.1 |
| Wikipedia, 500,000 | 499,900 | 243.0 | 18.7 | 85.5 / 90.1 / 89.5 |

Histogram and PGM changed the outer join loop from the probe table to the
virtual table for all six narrow ranges. Fixed estimation had the lowest
median total time at all six dataset/width pairs. These joins demonstrate
an improvement in row estimates and the cost of acting on them for this fixture.

### Choosing an index on held-out OpenStreetMap ways

The `trace` study asks whether paying to select an index saves time over
always using binary search on a fresh SQLite connection. Run the OSM
preprocessor on a local Geofabrik extract to produce both inputs. The
December 6, 2026 Washington, DC input has SHA-256
`ab5c2b0770e983289bd1f144a1d01d8fb2b6f82f846467f9fef396227b1d8e44`.
[Dated Geofabrik extract](https://download.geofabrik.de/north-america/us/district-of-columbia/district-of-columbia-261206.osm.pbf)

```sh
python3 scripts/prepare_osm.py data/district-of-columbia-261206.osm.pbf
./build/pgm_index_study trace --source osm:data/osm_dc_nodes.bin \
  --ways data/osm_dc_highways.tsv --calibration-queries 20000 --queries 100000 \
  --budget-bytes 65536 --order way --seed 560 --repeats 7 \
  --output-dir results/way-selector/way-100000-560
python3 scripts/index_cost.py results/way-selector/way-100000-560/trace.csv --budget-bytes 65536
```

The snapshot contains 1,970,928 nodes and 95,553 complete ways tagged
`highway`, including paths. The TSV preserves each way ID and its node order.
A seed selects a starting way in file order. Calibration consumes its quota
and discards the rest of the last calibration way. Evaluation starts at the
next way. The reader visits each way at most once, rejects duplicate way IDs,
and fails if it cannot supply both quotas. Ways in different sets can share
intersections. The `shuffled` control permutes the identical node references
separately inside each set.

For each repeat the selector times a fresh binary table, a sparse index sized
to fit the given budget, and PGM ε=64 on calibration roads only. It chooses
the lowest predicted setup plus lookup time for the specified evaluation
count. The byte cap applies to the deployed auxiliary index. Calibration
also pays for constructing a PGM candidate to learn its size. Candidates over
budget skip reads. With fewer than eight bytes available, binary is selected
directly. Both calibration and evaluation fetch `lat,lon` through SQLite and
check every coordinate against the source arrays.

The choice is frozen before evaluating the eligible candidates in random order
on fresh connections. `policy_total_ns` charges the entire calibration, including
discarded indexes, plus the selected connection setup, index build and reads.
The fixed-binary control pays only its own setup and reads. Common file loading,
trace preparation and reference-coordinate generation occur before timing.
`trace.csv` records the road split, per-candidate calibration, applied choice
and held-out timings. The Python command also reports a recommendation pooled
across calibration repeats and the measured one-shot outcomes.

The Windows host above used 64 KiB of auxiliary space as its cap. The sparse
index used 65,432 bytes (stride 241) and PGM used 59,448 bytes. Each table row
shows median milliseconds from three split seeds (560, 2026 and 314159) and
seven timing repeats per split. All cases used 20,000 calibration lookups.

| Held-out order | Lookups | Calibration | Selected policy including calibration | Fixed binary | Fixed sparse | Fastest eligible choice selected |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Way order | 100,000 | 37.63 | 56.77 | 19.30 | 19.29 | 13/21 |
| Way order | 400,000 | 37.98 | 119.65 | 82.12 | 81.09 | 12/21 |
| Shuffled | 100,000 | 38.84 | 60.65 | 22.51 | 21.28 | 13/21 |
| Shuffled | 400,000 | 38.95 | 131.00 | 97.43 | 92.28 | 19/21 |

The selector picked sparse 60 times and binary 24 times. It predicted the fastest
held-out choice in 57 of 84 trials and lost to fixed binary on all 84 after charging
calibration. A fixed sparse index was fastest in 71 trials and beat binary in all
21 shuffled 400,000-lookup trials. On that workload its median paired saving
was 5.42 ms. The PGM candidate alone took about 26 ms to set up during calibration.
These measurements cover one in-memory snapshot and one fresh deployment per fit.
