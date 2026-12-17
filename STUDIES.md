# Index selection in SQLite, DuckDB and PostgreSQL

[SQLite benchmark](README.md) · [Original results](result.md) · [Online switching](#switching-without-a-known-lookup-count) · [Snapshot sizes](#online-selection-across-snapshot-sizes)

The three-engine study compares Binary, Sparse, PGM and radix binary search
under a fixed memory budget. It measures both known lookup counts and
online switching. The original SQLite experiment asked the following question.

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

## Choosing binary, PGM or sparse for an index lifetime

This study measures the cost of selecting a search strategy on a new read-only snapshot. It compares one selector with always deploying binary search, PGM ε=64 or a sparse index of stride 123. Each deployment runs the same point lookups through a prepared SQL statement on one live connection. The extra index budget is 64 KiB.

```sh
cmake -S . -B build/reuse -DCMAKE_BUILD_TYPE=Release -DPGM_BUILD_DUCKDB=ON -DPGM_BUILD_REUSE_STUDY=ON
cmake --build build/reuse --config Release --target reuse_sqlite reuse_duckdb
python3 scripts/run_strategy_reuse.py --build-dir build/reuse --results-root results/my-reuse-study
```

The default run rank-samples 1M keys each from the Facebook and Wikipedia SOSD inputs. For each snapshot and repeat, the selector measures setup and 2,048 random point lookups per candidate. Given the planned lookup count, it minimizes measured setup plus that count times the measured cost per lookup. With all decisions frozen, it opens fresh deployments and executes a different random point stream. The selector pays for the entire calibration, the decision, the chosen index and the reads. Each fixed strategy pays its own setup and reads. Common snapshot loading, generating the evaluation stream and checking results are outside the timed sections.

The recorded lifetimes are 1K, 10K, 100K, 400K and 1M lookups. Measurements at different lifetimes share prefixes when using the same live deployment. The automatically chosen strategy runs independently of the fixed-strategy controls. The three repetitions use distinct seeds. The report compares against the single fixed strategy with the lowest observed mean total over the same mix of deployments. It also reports how much a cost-free, after-the-fact choice for each dataset and lifetime could save.

The launcher runs both engines sequentially. Use a fresh output directory. Each engine/dataset pair has `calibration.csv` and `trials.csv`; `reuse_summary.csv` contains the comparisons. A single executable also accepts `--source`, `--rows`, `--seed`, `--repeats`, `--calibration-queries`, `--horizons` and `--output-dir`.

### PostgreSQL and the metadata-only estimator

Use `--engine sqlite`, `--engine duckdb` or `--engine postgres` for independent runs. The PostgreSQL target uses a local server, its matching server headers and libpq. The experiment was tested with PostgreSQL 17.12. The backend loads the same sorted snapshot as the embedded adapters. It prepares a SQL statement that takes a bigint key and returns every matching value through a set-returning C function. Each lookup executes the statement using SPI. Candidate setup includes building the auxiliary index and preparing the statement. The backend connection, client transport and snapshot loading are outside the timer. Native PostgreSQL tables, B-tree indexes and planner estimates are outside this benchmark.

```sh
cmake -S . -B build/pg-study -DCMAKE_BUILD_TYPE=Release -DPGM_BUILD_SQLITE=OFF -DPGM_BUILD_POSTGRES=ON -DPGM_POSTGRES_ROOT=/path/to/postgresql
cmake --build build/pg-study --config Release --target reuse_postgres
python3 scripts/pg_bench_server.py start --bin-dir /path/to/postgresql/bin
```

Set the libpq environment variables printed by the server helper in the benchmark shell, including `PGPASSFILE`. On Windows add the PostgreSQL `bin` directory to `PATH` for libpq. The benchmark client and server must share filesystem paths. The local benchmark role needs permission to load the compiled C module. Functions are defined in the benchmark session's temporary schema.

```sh
python3 scripts/run_strategy_reuse.py --engine postgres --build-dir build/pg-study --results-root results/my-pg
python3 scripts/run_strategy_reuse.py --engine postgres --build-dir build/pg-study --results-root results/my-pg-32 --calibration-queries 32 --horizons 1000,10000
python3 scripts/run_metadata_study.py --engine postgres --build-dir build/pg-study --base-root results/my-pg --results-root results/my-meta-pg
python3 scripts/metadata_ablation.py results/my-meta-pg
python3 scripts/pg_bench_server.py stop --bin-dir /path/to/postgresql/bin
```

The metadata study trains on four synthetic distributions and holds out Facebook and Wikipedia. Each training repeat measures binary, PGM and sparse on the same 4,096 keys. The default 12 repeats use each of the six execution orders twice per distribution. For candidate `a` and planned lookup count `H`, each repeat contributes a predicted time difference from binary, `(setup_a − setup_binary) + H × (read_a − read_binary) / 4096`. The model retains the paired differences from each repeat. At deployment it samples up to 256 rank intervals, finds the nearest training distribution by duplicate frequency, local curvature and uneven key spacing, and selects the candidate with the lowest median time difference at `H`. Binary scores zero. Online timing includes the key statistics and the decision. The one-time training cost is reported separately.

The live control is the single candidate with the shortest aggregate time in the supplied base experiment. The runner freezes this control before training and times it again in a separate session on the same held-out keys as the estimator. The sessions run sequentially and their order reverses on the second repeat. The portfolio in `summary.csv` reports the measured estimator time in `direct_ms`, the fixed control time in `paired_control_ms` and their percentage change in `paired_direct_pct` (positive means slower). `metadata_ablation.py` also tests whether selecting a distribution-specific cost model improved the chosen paths over pooling the same synthetic training measurements. Use the same commands with an embedded engine's build and fixed-results root for SQLite or DuckDB.

To compare two frozen models, train the new model first, then pass both model directories and a fixed strategy to the comparison runner. Both estimators choose before the held-out keys are generated. If policies choose the same candidate, they share the measured setup and reads. Each estimator pays its own measured decision time. The fixed strategy pays only for its setup and reads. The runner accepts the original headerless model files and the paired model format.

```sh
python3 scripts/run_metadata_study.py --engine sqlite --build-dir build/reuse --train-only --results-root results/new-sqlite-model
python3 scripts/compare_metadata_models.py --engine sqlite --build-dir build/reuse --old-root results/metadata-sqlite-paired --new-root results/new-sqlite-model --control sparse123 --results-root results/sqlite-model-comparison
```

To combine the full-probe and 32-probe runs from each engine, pass each pair of result directories to the comparison script. It verifies the workload checksums, candidate sizes, seeds and trial order across engines before writing the live and replay tables.

```sh
python3 scripts/compare_strategy_engines.py --runs results/my-embedded results/my-embedded-32 --runs results/my-pg results/my-pg-32 --output results/my-comparison
```

### Fixed candidates, memory budgets and regret

The frozen-model comparison now measures binary, PGM ε=64 and sparse stride 123 through every horizon. Each dataset's `candidates.csv` includes paths that neither estimator chose. The comparison summary reports the best mean time per condition and both models' regret.

To vary the index budget while keeping the cost model frozen, use the following commands with the one-million-row model directory from `--train-only`. Change the engine and paths for DuckDB or PostgreSQL. The latter uses the local server configuration above.

```sh
python3 scripts/run_budget_study.py --engine sqlite --build-dir build/reuse --model-dir results/new-sqlite-model --output-dir results/caps/sqlite --repeats 6 --jobs 1
python3 scripts/summarize_budget_study.py --runs results/caps/sqlite --output-dir results/caps/tables
```

Pass several engine directories after `--runs` to verify identical seeds, queries, allocation sizes, candidate order and result checksums. Use fresh output directories. Each job is an independent single-threaded run for one dataset and repeat. The default runs them sequentially. Higher `--jobs` values introduce resource contention. Compare timings within a run and report the job count.

* One trial reuses the same point stream for every arm. It records setup once and cumulative SQL read times at 1K, 10K, 100K, 400K and 1M lookups. Adjacent repeats reverse a shuffled arm order. Horizons and budgets reuse measurements.
* The three designated candidates are binary, PGM ε=64 and a sparse index with stride `ceil(n / floor(cap / 8))`. Caps are 4, 8, 16, 32 and 64 KiB. The matched control uses the PGM buffer size measured offline, rounded down to whole sparse entries. Check the actual sizes in `cells.csv`.
* The estimator chooses a family before seeing test queries. Its original sparse costs were fitted at stride 123 (64 KiB). Other budgets test transfer of that choice, with a predetermined sparse stride. Policy totals reuse the chosen arm's measured setup and reads plus decision time. If PGM exceeds the cap, replay charges its setup and the replacement path, excluding PGM reads and teardown. The original metadata policy and historical rank sweeps use Binary as the replacement. New rank sweeps use the predicted alternative described below. The matched-control sizing pass is outside policy timing.
* For each dataset and horizon, the oracle is the lowest **mean** setup-plus-read time among eligible designated candidates. Aggregate regret is `100 × (sum of estimator times / sum of oracle times − 1)`. Best fixed uses one eligible family across the entire schedule. The CSV also reports the more optimistic per-repeat minimum and a separate bound allowing every measured stride that fits.

### Standalone RBS and RadixSpline comparison

`radix_study` compares the first matching rank on the shared sorted array.
The SQL adapters also support Compact RBS. RadixSpline is only in this standalone benchmark.
After the usual dependency and dataset setup, run from the repository root.

```sh
git -C third_party/SOSD submodule update --init --depth 1 -- competitors/rs
cmake -S . -B build/radix -DCMAKE_BUILD_TYPE=Release -DPGM_BUILD_SQLITE=OFF -DPGM_BUILD_RADIX_STUDY=ON
cmake --build build/radix --target radix_study radix_study_compact
ctest --test-dir build/radix -R "radix_.*correctness" --output-on-failure
build/radix/radix_study --check
build/radix/radix_study --bench 64 > radix-64.csv
```

`--check` verifies every stored key and sampled insertion positions on the four
1M snapshots at 4, 8, 16, 32 and 64 KiB. `--bench K [queries]` uses one of
these limits and defaults to 4M point hits per method per repeat. Ten repeats
rotate and reverse method order. Each method gets the same queries within a
repeat. Build and lookup times are separate. Run timing trials in isolation.

Binary, Sparse and PGM use the fixed settings above. Our RBS implementation
uses the largest prefix width b for which `4 * (2^b + 1)` bytes fit, including
the end offset. RadixSpline uses the same rule with half the budget for its
radix table and a fixed maximum error of 64. The SOSD-pinned headers are
adapted in the build directory for 64-bit keys on Windows and buffer capacity
reporting. RS checks both window edges when needed to preserve first-match
semantics. All methods report retained buffer capacity. Oversized structures
are built and flagged with `fits=0`, with lookup time left blank. This is
a retained memory limit, excluding temporary construction memory.

To measure the complete grid at 400K, 1M and 4M point hits, use a new
output directory. Each count is timed independently. The runner verifies the
row checks, byte counts, seed pairing, slot balance and rank checksums before
calculating medians. A positive `saving_pct` in `pairs.csv` means that PGM
took less time than the named fixed method. `total` includes one build.

```sh
python3 scripts/run_radix_study.py --exe build/radix/radix_study --out results/radix/speed
python3 scripts/run_radix_study.py --out results/radix/speed
```

The separate `radix_study_compact` target checks the sensitivity of the
4 KiB result to RBS's last offset. It uses the array length as that offset,
so 1,024 entries fit instead of 513 entries including a sentinel. Only RBS
changes. Keep these runs separate from the primary comparison.

```sh
build/radix/radix_study_compact --check
for n in 400000 1000000 4000000 16000000; do
    build/radix/radix_study_compact --bench 4 "$n" > "compact-$n.csv"
done
```

### Batched point lookups

`scripts/run_budget_study.py` accepts `--batch-size` on all three engines.
The default of 1 keeps the original prepared point query. Sizes 2–65536
pass an ordered vector of native signed 64-bit keys in one BLOB or bytea
parameter per SQL execution. SQLite uses a hidden virtual-table argument,
DuckDB uses `pgm_batch(?)`, and PostgreSQL runs `pg_temp.pgm_reuse_batch($1)`
through SPI. These in-process adapters seek once per input occurrence and
emit every matching value, including duplicates. The read timer includes
packing, binding, execution, fetching rows and accumulating the checksum.
The index budget covers retained index buffers only.

Run each engine separately with the same seed, dataset group, horizons and
repeat count. Use distinct output directories for the scalar and batch runs.
Each checkpoint flushes any partial batch. Batched candidate rows include
`batch_size` and cumulative `statements`. The runner verifies every block
against the sorted input. The estimator stays frozen and receives the
number of lookup keys, so a change in batch size tests model transfer.

```sh
python scripts/run_budget_study.py --engine duckdb --build-dir build/engine-release --datasets all --model-dir results/estimator-v2/models/duckdb --rank-dir results/rank-v3/filtered --jobs 1 --repeats 6 --seed 93200 --horizons 1000,10000 --batch-size 1 --output-dir results/example/b1/duckdb
python scripts/run_budget_study.py --engine duckdb --build-dir build/engine-release --datasets all --model-dir results/estimator-v2/models/duckdb --rank-dir results/rank-v3/filtered --jobs 1 --repeats 6 --seed 93200 --horizons 1000,10000 --batch-size 512 --output-dir results/example/b512/duckdb
python scripts/summarize_batches.py --runs results/example/b1/duckdb results/example/b512/duckdb --output results/example/RESULTS.ko.md
```

For the full schedule, use `--horizons 1000,10000,100000,400000,1000000,1500000,2000000,2500000,3000000,3500000,4000000`.
Pass completed serial result directories together to `summarize_batches.py`.
Use `--long-scalar` for additional 4M scalar directories to supplement the
short scalar runs above 10K. The report checks seeds, strategy order, buffer
sizes, fitted models and result checksums at matching checkpoints.

### Rank-error features and Ridge regression

The optional `rank-v1` selector targets the 1M-row hit-only point workload at PGM ε=64. A selector reads the snapshot's sampled keys, the expected lookup count and the cap. It never sees the dataset name, evaluation probes or measured candidate times. It uses the same frozen weights in the three adapters. Engine-specific SQL overhead is assumed to cancel when comparing strategies. The SQL measurements test how well that assumption holds.

#### Choosing RBS with the rank estimator

Pass `models/rank-rbs/rank.tsv` to any of the three `reuse_*` adapters for a
four-way choice. Existing `rank-v1` models keep the three-way choice. The
selector runs once per independent horizon, before building the selected
index. The live output is `rank_live.csv`. Each total includes the decision,
setup (including rejected PGM setup if it exceeds the cap), and SQL reads.

The rank selector also saves the lowest predicted cost choice among Binary,
the budget-specific Sparse stride and, when enabled, the matching RBS width.
The same candidate-specific margins apply to both choices. If PGM exceeds the cap after setup,
the live runner releases it and builds this alternative before reading any
keys. Binary remains available if the replacement also exceeds the cap.
`requested`, `on_pgm_reject` and `chosen` identify the original choice,
the planned replacement and the strategy that actually served the reads.

Live runs support `--batch-size` and default to `--rank-fallback next`.
Use `--rank-fallback binary` with a fresh output directory for the original
fallback on the same input. Each live horizon starts an independent run.

```sh
build/reuse/reuse_sqlite --source data/books_1M_uint64 --center-unsigned 1 --rows 1000000 --rank-model models/rank-rbs/rank.tsv --budget-bytes 65536 --horizons 1000,10000,100000 --repeats 1 --output-dir results/live-rbs
build/reuse/reuse_sqlite --source data/wiki_ts_200M_uint64 --rows 1000000 --rank-model models/rank-rbs/rank.tsv --budget-bytes 4096 --horizons 16000000 --batch-size 512 --seed 96500 --repeats 4 --output-dir results/live-wiki-next
```

The RBS prefix width is the largest calibrated width (9 through 14 bits)
whose 32-bit offset table fits. The last endpoint is the array length.
Below 2 KiB the selector disables RBS. For each width b we sample 256 pairs
of sorted ranks per distance at 1, 4 and 16 times the next power of two
above or equal to N / 2^b. The three fractions sharing the same prefix
predict RBS setup and per-lookup time relative to Binary. They require no
index construction or calibration queries at selection time.

The default `models/rank-rbs/rank.tsv` uses `rank-rbs-v3`. Binary is the
zero-cost reference for all predicted differences. For PGM, each Sparse
stride and each RBS prefix width, the selector adds the grouped
cross-validation mean absolute error (MAE) to each cost component.
For a known number of lookups H, the score in nanoseconds is
`(setup_delta + setup_MAE) + H * (seek_delta + seek_MAE)`. Lower wins.
The same log-stride interpolation applies to Sparse estimates and MAEs.
The PGM size screen is independent of the timing margins.

The base and RBS trainers operate on separate synthetic timing runs.
Within each profile they rank complete rounds by the sum of all arms'
read times, including Binary. They keep the fastest quarter, rounding
down (6 of 24 base rounds and 5 of 21 RBS rounds in the shipped fit).
Each regression uses medians of paired differences in the retained rounds.
All evaluation repeats are reported. These coefficients target 1M rows
on the calibration hardware. Use `models/rank-rbs-v2/rank.tsv` to reproduce
the previous mixed training filter and RBS-only margin.

For a budget sweep, pass `--rank-dir models/rank-rbs` to
`scripts/run_budget_study.py` and use `scripts/summarize_rank_study.py`.
The `rank` policy uses the fitted margins, `rank_raw` disables all margins
with identical regression coefficients and `rank_base` uses the original
three candidates without margins. The v3 sweep records raw deltas and
the three margins separately in `rank.csv`. The sweep times every fixed
path for evaluation. Its result tables reconstruct each policy's time from
the selected path and the measured decision cost. The native DB planners
and index types remain unchanged.

To recalibrate, first run the base training commands below. The RBS fit
inherits the filter from the base fit. Older base fits without MAEs need
to be regenerated from their training CSVs.

```sh
for i in 1 2 3; do
    build/reuse/rank_training --rbs "rbs-train-$i.csv"
done
python3 scripts/fit_rbs_cost.py --base-dir results/ridge-fast --training rbs-train-1.csv rbs-train-2.csv rbs-train-3.csv --output-dir results/my-rbs-model
```

#### Switching without a known lookup count

`--rank-online 1` starts one live session per repeat on Binary. The
benchmark driver uses `--horizons` for reporting and stopping. The selector
receives the frozen model, the sorted snapshot and a retained-buffer budget.
It never receives the stopping point. The following example uses a 4 KiB cap.

```sh
build/reuse/reuse_sqlite --source data/fb_200M_uint64 --rows 1000000 \
  --rank-model models/rank-rbs/rank.tsv --rank-online 1 --budget-bytes 4096 \
  --batch-size 512 --horizons 1024,10240,100352,1000448,16000000 \
  --repeats 1 --output-dir results/online-example
```

The model predicts setup cost and cost per key relative to Binary. For
strategy `i` currently serving probes and a faster eligible `j`, review the
choice when the number of keys already served by `i` reaches
`ceil(max(0, setup_j) / (seek_i - seek_j))`. The setup of `i` is sunk.
For v3, both strategies' seek costs and the replacement's setup cost
include the same MAEs used by the static selector. These are model
estimates, so the classical two-option
ski rental bound does not apply.

The selector checks the earliest threshold before each new SQL request.
If several alternatives cross it during one batch, it chooses the largest
predicted saving after setup. A switch releases the old index, builds the
replacement, checks its allocation and resets the counter. A rejected index
is disabled for the rest of that stream. The selector tries any other
candidate that has paid for itself or rebuilds the previous strategy.
The cap covers retained buffers and can be exceeded during a rejected build.

All three adapters keep their connection open. SQLite recreates the virtual
table and statement. DuckDB replaces the scan source's index and PostgreSQL
replaces the backend's search strategy while keeping the prepared SPI plan.
`rank_online.csv` reports cumulative times, checksum, retained bytes and
switch counts. `rank_switches.csv` logs each build attempt, including
rejections. Its threshold is the earliest review point for the active
strategy. A final request never causes a subsequent build.

`--rank-online paired` compares online switching, fixed RBS and the original
selector supplied with each stopping point. Without `--budget-bytes` this
mode evaluates 4, 8, 16, 32 and 64 KiB. The two controls share a measured
SQL path when they request the same index. Each distinct path is timed up
to its last required checkpoint. Adjacent repetitions reverse path order.
The runner rounds checkpoints up to full batches so adding observations
cannot change the request boundaries. The executable also accepts partial
batches and flushes them at each checkpoint.

```sh
python3 scripts/run_online_study.py --engine sqlite --build-dir build/reuse --output-dir results/online/sqlite
python3 scripts/run_online_study.py --engine duckdb --build-dir build/reuse --output-dir results/online/duckdb
# Use the local server and libpq environment described above.
python3 scripts/run_online_study.py --engine postgres --build-dir build/pg-study --output-dir results/online/postgres
python3 scripts/summarize_online_study.py --runs results/online/sqlite results/online/duckdb results/online/postgres --output results/online/RESULTS.ko.md
```

#### Online selection across snapshot sizes

Use `--rank-model models/rank-sizes/rank.tsv` with any of the three adapters.
The runner defaults to this bundle when `--rows` differs from 1,000,000.
It keeps the original v3 file for the default 1M experiment. A standalone
model still requires an exact row count.

The bundle chooses the calibration size M minimizing max(N/M, M/N) for
snapshot size N. Ties use the larger M. The three calibrations use 100K,
1M and 4M synthetic rows. At each cap, the model scales PGM and RBS
setup costs and their setup MAEs by N/M. It scales the PGM size estimate
by the same factor. Sparse uses the calibrated cost for the same byte
budget and builds at stride ceil(N / floor(cap / 8)). The break-even
rule, error penalties and memory checks stay the same. The selector
sees no future lookup count. File loading happens before session timing.

The control `models/rank-sizes/scaled.tsv` contains only the original
1M calibration and uses the same scaling rules. `--compare-rank` adds
this second online path to the paired run and records its transitions
in `rank_reference_switches.csv`. Both policies use identical weights at
500K and 1M rows. Timing differences there measure run-to-run variation.

The following sweep uses the local uncompressed Facebook and Wikipedia
files and the original Books and OSM CellIDs archives. The preparation
step verifies the decoded SOSD checksums and samples every 50th or
200th key respectively. All six snapshot sizes divide the 4M samples.

```sh
python3 scripts/prepare_size_study.py --output-dir results/sizes/data
for n in 100000 4000000 250000 2000000 500000 1000000; do
  for engine in sqlite duckdb postgres; do
    dir=build/reuse
    if [ "$engine" = postgres ]; then dir=build/pg-study; fi
    python3 scripts/run_online_study.py --build-dir "$dir" --engine "$engine" \
      --rows "$n" --snapshot-dir results/sizes/data --rank-model models/rank-sizes/rank.tsv \
      --compare-rank models/rank-sizes/scaled.tsv --repeats 2 \
      --horizons 1000,10000,50000,100000,200000,400000 --output-dir "results/sizes/eval/$n/$engine"
  done
done
python3 scripts/summarize_size_study.py --root results/sizes/eval --output results/sizes/RESULTS.ko.md
```

For the longer 4 KiB runs, use a fresh output root and replace the
horizon flags with `--budget-bytes 4096 --seed 98400 --horizons 100000,400000,1000000,2000000`.
The summary checks both transition logs, budgets, SQL checksums,
execution order and model hashes across all three engines.

For fixed-strategy counts, run each adapter with the same snapshot,
row count, batch size, seed and repeats. Use `--budget-sweep 1`,
`--metadata-model` pointing at the engine's existing paired model,
`--rank-model models/rank-sizes/rank.tsv` and
`--horizons 1024,10240,50176,100352`. Place each run under
`results/sizes/fixed/<rows>/<engine>/<dataset>` and pass
`--fixed-root results/sizes/fixed` to the size summary. Only measured
candidate paths contribute to those counts.

To refit the two new sizes, keep the original 1M weights and collect
three independent timing runs per synthetic profile on the target machine.

```sh
mkdir -p results/sizes/train
for i in 1 2 3; do
  for n in 100000 4000000; do
    build/reuse/rank_training --rows "$n" "results/sizes/train/$n-$i-base.csv"
    build/reuse/rank_training --rbs --rows "$n" "results/sizes/train/$n-$i-rbs.csv"
  done
done
python3 scripts/prepare_size_study.py --training-dir results/sizes/train --output-dir results/sizes/models
```

#### Training the three-candidate model

For an interval with left, middle and right ranks a, m and b, the feature is the absolute difference between m and the straight-line prediction from the two endpoint keys. We reuse 256 sampled intervals at widths of one, two and four intervals. At each width the model uses median error, 90th percentile error and the fraction above 2ε. Flat intervals are skipped. Duplicate rate, local bend and span skew are included in both regressions. The `basic.tsv` ablation uses just these original three features.

Build with `PGM_BUILD_REUSE_STUDY=ON`. The example uses the SQLite build directory and the previous estimator directory from above. All model and result directories must be fresh.

```sh
cmake --build build/reuse --config Release --target rank_training reuse_sqlite
build/reuse/rank_training train1.csv
build/reuse/rank_training train2.csv
build/reuse/rank_training train3.csv
python3 scripts/fit_rank_cost.py --training train1.csv train2.csv train3.csv --all-rounds --output-dir results/ridge-all
python3 scripts/fit_rank_cost.py --training train1.csv train2.csv train3.csv --fast-quartile --output-dir results/ridge-fast
build/reuse/reuse_sqlite --source data/fb_200M_uint64 --rank-model results/ridge-fast/rank.tsv --budget-bytes 4096 --horizons 1000000 --repeats 1 --output-dir results/rank-live
python3 scripts/run_budget_study.py --engine sqlite --build-dir build/reuse --model-dir results/new-sqlite-model --rank-dir results/ridge-fast --seed 93200 --output-dir results/rank-check/sqlite
python3 scripts/summarize_rank_study.py --runs results/rank-check/sqlite --replay-dir results/ridge-all --output-dir results/rank-check/tables
```

* `rank_training` generates 48 synthetic snapshots from four trends, four gap dispersions and three duplicate rates. It times construction and 65,536 lower-bound hits per arm using the shared C++ strategy classes. Each run has eight probe streams, each arm occupies each slot once, and rerunning uses the same seeds. The three files provide 24 timing repeats per profile. The trainer checks the returned first match across arms. The SQL benchmark separately fetches every duplicate.
* Training takes medians of paired setup and per-hit time differences from binary. The default `--fast-quartile` keeps complete rounds with the lowest summed read time across **all** arms. This targets lower-contention measurements and can bias estimates under load. Use `--all-rounds` for the unfiltered comparison. The regularization strength minimizes synthetic validation error, with all duplicate rates of a trend/dispersion combination held out together. No SOSD timings enter the fit.
* Each non-binary arm gets a predicted setup and per-hit difference. The selector compares their sum at the supplied horizon against zero. A fixed budget determines the sparse stride. The model interpolates the two nearest calibrated values in log stride and clips outside the calibrated range. A lower estimate of log PGM bytes screens likely oversize builds using the 10th percentile validation residual. This estimate can be wrong. Standalone `--rank-model` verifies the actual buffer before reads and charges rejected builds before using the fallback in `rank_live.csv`.
* The budget study adds `rank_features.csv` and `rank.csv` with predictions, choices and selection time recorded before test queries. As in the earlier sweep, the matched cap is obtained from an offline allocation measurement. Summary rows marked `native` use the C++ decision and shared SQL trajectory. Optional `replay` rows change the coefficients on the same measurements and reuse the native decision time for the same feature set. Both include decision, setup, reads and any discarded setup. Pass multiple engine directories to `--runs` to check matching inputs and results.

#### Books and OSM CellIDs holdout

Keep the trained models fixed. The default `--datasets original` uses Facebook and Wikipedia.
`--datasets holdout` runs only Books and OSM CellIDs, while `--datasets all` includes all four.
OSM CellIDs here is the SOSD key distribution. The separate OSM DC traces use different data.

```sh
python3 scripts/prepare_sosd_holdout.py --download
python3 scripts/run_budget_study.py --datasets holdout --engine sqlite --build-dir build/reuse --model-dir results/new-sqlite-model --rank-dir results/ridge-fast --seed 93200 --repeats 6 --jobs 1 --output-dir results/holdout/sqlite
python3 scripts/summarize_rank_study.py --runs results/holdout/sqlite --replay-dir results/ridge-all --output-dir results/holdout/tables
```

Preparation needs curl and Python 3.14+ or the Python `zstandard` package. It streams
the two SOSD 800M archives (7.76 GB compressed), verifies each decoded MD5, and
keeps ranks 0, 800, …, 799999200. Each 1M file contains the original uint64 keys.
Its JSON record includes the sampled range, distinct count and SHA-256.
The runner passes `--center-unsigned 1` for these two sources. Use the same flag
when calling a reuse executable directly. The loader subtracts 2^63 exactly
to preserve all ranks and key gaps in signed SQL integers. It rejects UINT64_MAX,
which maps to the PGM sentinel. The default loader would drop 1 Books key
and 189,253 OSM CellIDs in these samples.
Omit `--download` when the archives already exist under `data/`.

Use separate output directories and the corresponding previous model for each engine.
For concurrent runs use `--jobs 12 --seed 91700` on each engine in turn. Compare runs
with the same dataset group, seeds, concurrency and model fits in one `--runs` list.

## Event-log range estimates and access paths

This separate study asks whether the expected number of events in a one-hour window helps choose between the timestamp and device indexes for an error-count query. Each seed produces 1M synthetic events over 96 hours and 128 device groups. The runner measures eight windows each from quiet, normal and burst hours, five times each. The seed controls the event distribution, window selection and trial order. The two physical layouts hold the events, windows and aggregate answers fixed while changing insertion order.

```sh
cmake -S . -B build/events -DCMAKE_BUILD_TYPE=Release -DPGM_BUILD_DUCKDB=ON -DPGM_BUILD_EVENT_STUDY=ON
cmake --build build/events --config Release --target pgm_event_sqlite_stat1 pgm_event_sqlite_stat4 pgm_event_duckdb
python3 scripts/run_event_study.py --build-dir build/events --results-root results/my-event-study
```

Each binary also accepts `--output-dir`, `--rows`, `--seed`, `--repeats`, `--windows-per-regime` and `--layout chronological|shuffled`. The combined runner requires a fresh results directory. It writes both layouts and seeds (560 and 2026), checks the event and result fingerprints, and produces `event_windows.csv` and `event_summary.csv` for each layout/seed. The SQL aggregate returns both a count and a sum of matching event IDs, checked against a separate traversal of the generated rows.

Every policy runs the query it chooses. PGM ε=64, an equal-byte equi-depth histogram and two exact binary searches estimate the time-window cardinality using the same sorted timestamp snapshot. A simple policy picks the path with fewer candidate rows, using known per-device counts. SQLite also tests each estimate with two SQL `likelihood()` terms, so its planner can choose freely. The two hint factors multiply to the estimated interval fraction. SQLite STAT1 and STAT4 each have a native `ANALYZE` baseline and two forced B-tree controls. DuckDB records the observed operator on an analyzed native table with two ART indexes. Its controlled candidates are two non-covering row-offset indexes into the same event array, used by a DuckDB table function.

Window totals include estimation, SQL preparation and result retrieval. The summary also gives a 24-window pass including one model build. Data loading, construction of the two available access paths and native `ANALYZE` precede timing. The pre-existing sorted timestamp vector occupies 8 MB at 1M rows. The per-device frequency array uses another 1,024 bytes. The fastest forced path for each window is determined by its median measured time across repeats.

## Clean checkout: build and run

A fresh clone contains the project code and [result.md](result.md), but not the external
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
suffix, or set `RESULTS_ROOT` to an explicit path. The report defaults to
`$RESULTS_ROOT/report.md`. Set `REPORT_OUTPUT` to override that path. The report generator aggregates result directories directly beneath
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
  --output results/experiment_YYYYMMDDTHHMMSSZ/report.md \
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
with `#`). Native page sizes come from SQLite `dbstat`. Auxiliary index bytes
count the buffers retained after construction. PGM counts capacity for both
segments and level offsets, sparse counts high-key capacity, STX counts allocated
nodes, and binary uses zero bytes. The budget excludes the snapshot, inline
objects, allocator overhead and temporary construction space. The PGM total-footprint denominator
uses the logical in-memory key/value arrays plus the measured PGM index; native
total footprint uses actual table and secondary-index pages. The two
representations have different overhead, so their totals are reported with
that measurement distinction.

The repository ignores generated files under `results/`. The published SQLite
report and its figures live in [result.md](result.md) and `docs/figures/`.
Rerun the corresponding benchmark to generate per-query latency files.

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

### Historical measurements on the Windows study host

The historical tables below count occupied PGM elements. Current runs count
reserved capacity, which can change eligibility and break-even estimates.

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

The historical run used a 64 KiB cap. The sparse index used 65,432 bytes
(stride 241). The PGM occupied 59,448 bytes but retained 87,552 bytes on
this Windows build, so it exceeds today's cap. Each historical table row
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
