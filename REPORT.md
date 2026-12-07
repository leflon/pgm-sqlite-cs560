# PGM-index in SQLite: space and read-latency results

> This report addresses whether a PGM index reduces the memory consumed by a secondary index once used behind SQLite's read-only virtual-table interface, and what read-latency cost or benefit accompanies that change. It does not assume that PGM wins.

## Machine and software

- CPU: Apple M1; 8 physical / 8 logical cores.
- L3 cache detected: 0 B. Effective cache threshold: 12.00 MiB (12,582,912 B); source: Apple Silicon P-cluster shared L2 LLC (12 MiB P-cluster, 4 MiB E-cluster; no separate CPU L3 sysctl).
- RAM: 8.00 GiB (8,589,934,592 B); OS: Darwin 27.0.0 arm64.
- SQLite: 3.46.1.
- PGM-index revision: `c6fcf3d34e55eb0061b01e2f49dfcbdb711f1407`; SOSD revision: `f52f4cba01dfcd37f1574551fccef00198863b88`.
- Correctness status in collected runs: **PASS**.

This report describes the host recorded above. Hardware-counter status: Host OS is Darwin/macOS (arm64); Linux perf_events (perf stat LLC-load-misses) is not supported by the XNU kernel.

## Result in brief

- On `data/fb_200M_uint64` (n=1,000,000), Setup 3 at ε=64 stores 3,080 index bytes versus Setup 2's 18,563,040 bytes (6,027x smaller). This compares the in-memory index structures, not total table footprints.
- Native SQLite's secondary-index pages are 14,987,264 B out of 33,169,408 table+index page bytes (45.18% of those pages, versus the earlier 42.5% estimate). By these index-size metrics the PGM structure is 4,866x smaller than SQLite's index pages; the two storage accounting methods are not identical.
- On the same sample, point-query p50 was 417 ns for Setup 3 and 1,417 ns for Setup 4 (native SQLite). This is a result for this dataset, machine, and run—not a general speed claim.
- On the 1,000,000-key dense dataset, Setup 3 ε=64 mean point latency was 401.29 ns faster than Setup 1 binary search.

## Correctness validation

Before timing, each setup is checked against an independent linear-scan reference on the validation subset recorded in the table (or the full dataset when smaller). A mismatch aborts the run. The read-only check also attempts an `UPDATE` against each virtual table and records SQLite's rejection and unchanged `total_changes`; native-table fixture construction happens before timing.

| Setup | Dataset | n | Point checks | Range checks | Status |
| --- | --- | --- | --- | --- | --- |
| binary | data/fb_200M_uint64_validation | 100,000 | 10,000 | 10,000 | PASS |
| binary | data/osm_dc_nodes.bin_validation | 100,000 | 10,000 | 10,000 | PASS |
| binary | data/wiki_ts_5M_uint64_validation | 100,000 | 10,000 | 10,000 | PASS |
| binary | uniform_dense_1000000_validation | 100,000 | 10,000 | 10,000 | PASS |
| btree | data/fb_200M_uint64 | 100,000 | 10,000 | 10,000 | PASS |
| btree | data/fb_200M_uint64_validation | 100,000 | 10,000 | 10,000 | PASS |
| btree | data/osm_dc_nodes.bin_validation | 100,000 | 10,000 | 10,000 | PASS |
| btree | data/wiki_ts_5M_uint64_validation | 100,000 | 10,000 | 10,000 | PASS |
| btree | uniform_dense_1000000_validation | 100,000 | 10,000 | 10,000 | PASS |
| floor | uniform_dense_1000000_validation | 100,000 | 10,000 | 10,000 | PASS |
| native_sqlite | data/fb_200M_uint64_validation | 100,000 | 10,000 | 10,000 | PASS |
| native_sqlite | data/osm_dc_nodes.bin_validation | 100,000 | 10,000 | 10,000 | PASS |
| native_sqlite | data/wiki_ts_5M_uint64_validation | 100,000 | 10,000 | 10,000 | PASS |
| native_sqlite | uniform_dense_1000000_validation | 100,000 | 10,000 | 10,000 | PASS |
| osm_range_pgm_eps64 | osm_dc_node_id_ranges | 1,958,269 | 0 | 10,000 | PASS |
| osm_route_pgm_eps64 | osm_dc_route_clustered | 1,958,269 | 100,000 | 0 | PASS |
| pgm_eps1024 | data/fb_200M_uint64_validation | 100,000 | 10,000 | 10,000 | PASS |
| pgm_eps1024 | data/osm_dc_nodes.bin_validation | 100,000 | 10,000 | 10,000 | PASS |
| pgm_eps1024 | data/wiki_ts_5M_uint64_validation | 100,000 | 10,000 | 10,000 | PASS |
| pgm_eps1024 | uniform_dense_1000000_validation | 100,000 | 10,000 | 10,000 | PASS |
| pgm_eps16 | data/fb_200M_uint64_validation | 100,000 | 10,000 | 10,000 | PASS |
| pgm_eps16 | data/osm_dc_nodes.bin_validation | 100,000 | 10,000 | 10,000 | PASS |
| pgm_eps16 | data/wiki_ts_5M_uint64_validation | 100,000 | 10,000 | 10,000 | PASS |
| pgm_eps16 | uniform_dense_1000000_validation | 100,000 | 10,000 | 10,000 | PASS |
| pgm_eps256 | data/fb_200M_uint64_validation | 100,000 | 10,000 | 10,000 | PASS |
| pgm_eps256 | data/osm_dc_nodes.bin_validation | 100,000 | 10,000 | 10,000 | PASS |
| pgm_eps256 | data/wiki_ts_5M_uint64_validation | 100,000 | 10,000 | 10,000 | PASS |
| pgm_eps256 | uniform_dense_1000000_validation | 100,000 | 10,000 | 10,000 | PASS |
| pgm_eps64 | data/fb_200M_uint64 | 100,000 | 10,000 | 10,000 | PASS |
| pgm_eps64 | data/fb_200M_uint64_validation | 100,000 | 10,000 | 10,000 | PASS |
| pgm_eps64 | data/osm_dc_nodes.bin_validation | 100,000 | 10,000 | 10,000 | PASS |
| pgm_eps64 | data/wiki_ts_5M_uint64_validation | 100,000 | 10,000 | 10,000 | PASS |
| pgm_eps64 | uniform_dense_1000000_validation | 100,000 | 10,000 | 10,000 | PASS |

## Setup decomposition (mean ns/query)

All decomposition values below use `uniform_dense_1000000` on the machine above.
Each delta is left setup minus right setup; a negative value means the left setup measured faster.

| Comparison | Point Δ ns | Range Δ ns |
| --- | --- | --- |
| Setup 1 − Setup 0: binary search cost, interface removed | 552.59 | 2,717.80 |
| Setup 3 ε=64 − Setup 0: PGM search cost, interface removed | 151.29 | -1,780.90 |
| Setup 3 ε=64 vs Setup 1: PGM vs binary baseline | -401.29 | -4,498.70 |
| Setup 2 vs Setup 4: B-tree-family comparison (implementation differs) | -900.79 | -51,642.50 |
| Setup 3 ε=64 vs Setup 4: end-to-end PGM vs native SQLite | -959.52 | -52,231.30 |

The Setup 2 structure is STX's in-memory B+tree, while Setup 4 is SQLite's own B-tree. They are the same B-tree family but not identical implementations, so this is an interface-plus-implementation comparison, **not** a mathematically pure interface-only delta. Setup 3 vs Setup 4 is the end-to-end result and must be read together with Setup 3 vs Setup 0 and Setup 1 vs Setup 0.

These are single-run sample means; setup timings were collected sequentially, not in randomized repeated trials. Small or negative deltas (including Setup 3 ε=64 − Setup 0 for dense range scans, if present) can reflect run-to-run noise and are not evidence that adding a search makes the operation intrinsically faster. The per-query distributions are retained for reanalysis.

## Index and total footprint

| Dataset | Setup | n | Footprint basis | Data/table (B) | Index (B) | Total (B) | Index / total (%) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| data/fb_200M_uint64 | btree | 100,000 | logical arrays + index | 1,600,000 | 1,856,960 | 3,456,960 | 53.717 |
| data/fb_200M_uint64 | pgm_eps64 | 100,000 | logical arrays + index | 1,600,000 | 136 | 1,600,136 | 0.008 |
| data/fb_200M_uint64 | btree | 1,000,000 | logical arrays + index | 16,000,000 | 18,563,040 | 34,563,040 | 53.708 |
| data/fb_200M_uint64 | pgm_eps64 | 1,000,000 | logical arrays + index | 16,000,000 | 3,080 | 16,003,080 | 0.019 |
| data/fb_200M_uint64 | btree | 10,000,000 | logical arrays + index | 160,000,000 | 185,625,744 | 345,625,744 | 53.707 |
| data/fb_200M_uint64 | pgm_eps64 | 10,000,000 | logical arrays + index | 160,000,000 | 205,736 | 160,205,736 | 0.128 |
| data/fb_200M_uint64 | btree | 99,999,998 | logical arrays + index | 1,599,999,968 | 1,856,251,152 | 3,456,251,120 | 53.707 |
| data/fb_200M_uint64 | pgm_eps64 | 99,999,998 | logical arrays + index | 1,599,999,968 | 4,127,144 | 1,604,127,112 | 0.257 |
| data/fb_200M_uint64 | btree | 25,000,000 | logical arrays + index | 400,000,000 | 464,063,584 | 864,063,584 | 53.707 |
| data/fb_200M_uint64 | pgm_eps64 | 25,000,000 | logical arrays + index | 400,000,000 | 803,496 | 400,803,496 | 0.200 |
| data/fb_200M_uint64 | btree | 500,000 | logical arrays + index | 8,000,000 | 9,282,096 | 17,282,096 | 53.709 |
| data/fb_200M_uint64 | pgm_eps64 | 500,000 | logical arrays + index | 8,000,000 | 840 | 8,000,840 | 0.010 |
| data/fb_200M_uint64 | btree | 5,000,000 | logical arrays + index | 80,000,000 | 92,813,312 | 172,813,312 | 53.707 |
| data/fb_200M_uint64 | pgm_eps64 | 5,000,000 | logical arrays + index | 80,000,000 | 63,440 | 80,063,440 | 0.079 |
| data/fb_200M_uint64 | btree | 49,999,999 | logical arrays + index | 799,999,984 | 928,126,288 | 1,728,126,272 | 53.707 |
| data/fb_200M_uint64 | pgm_eps64 | 49,999,999 | logical arrays + index | 799,999,984 | 1,918,504 | 801,918,488 | 0.239 |
| uniform_dense_1000000 | btree | 1,000,000 | logical arrays + index | 16,000,000 | 18,563,040 | 34,563,040 | 53.708 |
| uniform_dense_1000000 | pgm_eps16 | 1,000,000 | logical arrays + index | 16,000,000 | 48 | 16,000,048 | 0.000 |
| uniform_dense_1000000 | pgm_eps64 | 1,000,000 | logical arrays + index | 16,000,000 | 48 | 16,000,048 | 0.000 |
| uniform_dense_1000000 | pgm_eps256 | 1,000,000 | logical arrays + index | 16,000,000 | 48 | 16,000,048 | 0.000 |
| uniform_dense_1000000 | pgm_eps1024 | 1,000,000 | logical arrays + index | 16,000,000 | 48 | 16,000,048 | 0.000 |
| uniform_dense_1000000 | native_sqlite | 1,000,000 | SQLite dbstat pages | 15,208,448 | 12,001,280 | 27,209,728 | 44.107 |
| data/fb_200M_uint64 | btree | 1,000,000 | logical arrays + index | 16,000,000 | 18,563,040 | 34,563,040 | 53.708 |
| data/fb_200M_uint64 | pgm_eps16 | 1,000,000 | logical arrays + index | 16,000,000 | 41,392 | 16,041,392 | 0.258 |
| data/fb_200M_uint64 | pgm_eps64 | 1,000,000 | logical arrays + index | 16,000,000 | 3,080 | 16,003,080 | 0.019 |
| data/fb_200M_uint64 | pgm_eps256 | 1,000,000 | logical arrays + index | 16,000,000 | 296 | 16,000,296 | 0.002 |
| data/fb_200M_uint64 | pgm_eps1024 | 1,000,000 | logical arrays + index | 16,000,000 | 104 | 16,000,104 | 0.001 |
| data/fb_200M_uint64 | native_sqlite | 1,000,000 | SQLite dbstat pages | 18,182,144 | 14,987,264 | 33,169,408 | 45.184 |
| data/osm_dc_nodes.bin | btree | 1,958,269 | logical arrays + index | 46,998,456 | 36,351,168 | 83,349,624 | 43.613 |
| data/osm_dc_nodes.bin | pgm_eps16 | 1,958,269 | logical arrays + index | 46,998,456 | 213,216 | 47,211,672 | 0.452 |
| data/osm_dc_nodes.bin | pgm_eps64 | 1,958,269 | logical arrays + index | 46,998,456 | 58,872 | 47,057,328 | 0.125 |
| data/osm_dc_nodes.bin | pgm_eps256 | 1,958,269 | logical arrays + index | 46,998,456 | 17,128 | 47,015,584 | 0.036 |
| data/osm_dc_nodes.bin | pgm_eps1024 | 1,958,269 | logical arrays + index | 46,998,456 | 6,536 | 47,004,992 | 0.014 |
| data/osm_dc_nodes.bin | native_sqlite | 1,958,269 | SQLite dbstat pages | 68,911,104 | 27,389,952 | 96,301,056 | 28.442 |
| osm_dc_route_clustered | pgm_eps64 | 1,958,269 | logical arrays + index | 46,998,456 | 58,872 | 47,057,328 | 0.125 |
| data/wiki_ts_5M_uint64 | btree | 1,000,000 | logical arrays + index | 16,000,000 | 18,422,720 | 34,422,720 | 53.519 |
| data/wiki_ts_5M_uint64 | pgm_eps16 | 1,000,000 | logical arrays + index | 16,000,000 | 36,944 | 16,036,944 | 0.230 |
| data/wiki_ts_5M_uint64 | pgm_eps64 | 1,000,000 | logical arrays + index | 16,000,000 | 10,432 | 16,010,432 | 0.065 |
| data/wiki_ts_5M_uint64 | pgm_eps256 | 1,000,000 | logical arrays + index | 16,000,000 | 2,048 | 16,002,048 | 0.013 |
| data/wiki_ts_5M_uint64 | pgm_eps1024 | 1,000,000 | logical arrays + index | 16,000,000 | 560 | 16,000,560 | 0.003 |
| data/wiki_ts_5M_uint64 | native_sqlite | 1,000,000 | SQLite dbstat pages | 16,252,928 | 13,033,472 | 29,286,400 | 44.504 |

Native SQLite page sizes come from `dbstat`. For virtual-table setups, the data estimate is the logical in-memory key/value arrays and the index is the strategy's reported in-memory index size. These are different representations, so compare the index columns and percentages with care; they are not byte-for-byte equivalent total-footprint measurements. `Index / total` is the index divided by data-plus-index bytes.

## PGM epsilon sweep

- Space plot: ![PGM index size by epsilon](results/experiment/plots/pgm_space_vs_epsilon.png)
- Latency plot: ![PGM latency percentiles by epsilon](results/experiment/plots/pgm_latency_vs_epsilon.png).

The plotted epsilon sweep uses `data/fb_200M_uint64` with n=1,000,000.
The epsilon axis and plotted metric axis are logarithmic so the space/time changes remain visible across orders of magnitude. Each point's p50/p95/p99 and per-query latency are preserved in the raw `query_latencies.csv` files. PGM index sizes use `PGMIndex::size_in_bytes()` (all levels and level offsets), and segment counts/segment bytes are also written to the summary.

## Cache-crossover analysis

- Plot: ![Cache crossover sweep](results/experiment/plots/cache_crossover.png)

**Predicted versus observed:**

- Theoretical crossings use the detected effective cache size (12,582,912 B) and the largest measured index-bytes-per-key: Setup 2 is 18.5625 B/key (estimated crossing 677,867 keys), and Setup 3 ε=64 is 0.041271 B/key (estimated crossing 304,881,820 keys). These are linear size estimates, not observed cache events.
- Setup 2 around its predicted threshold: n=500,000, point p50=375 ns and n=1,000,000, point p50=458 ns (nearest p50 ratio after/before=1.22x). Setup 3 ε=64: n=99,999,998, point p50=667 ns and outside measured size range (no measured before/after pair).
- Across the full measured range, Setup 2 p50 changed from 250 ns at n=100,000 to 5,708 ns at n=99,999,998 (22.83x).
- Across the full measured range, Setup 3 ε=64 p50 changed from 250 ns at n=100,000 to 667 ns at n=99,999,998 (2.67x).
- Across those nearest Setup 2 points, p50 changed by 1.22x. Latency alone cannot establish that cache misses caused the change; interpret the trend with direct cache counters and repeated runs.

| n keys | Setup 2 index (B) | Setup 2 point p50 (ns) | Setup 3 ε=64 index (B) | Setup 3 point p50 (ns) |
| --- | --- | --- | --- | --- |
| 100,000 | 1,856,960 | 250 | 136 | 250 |
| 500,000 | 9,282,096 | 375 | 840 | 250 |
| 1,000,000 | 18,563,040 | 458 | 3,080 | 375 |
| 5,000,000 | 92,813,312 | 542 | 63,440 | 541 |
| 10,000,000 | 185,625,744 | 584 | 205,736 | 542 |
| 25,000,000 | 464,063,584 | 666 | 803,496 | 583 |
| 49,999,999 | 928,126,288 | 1,042 | 1,918,504 | 625 |
| 99,999,998 | 1,856,251,152 | 5,708 | 4,127,144 | 667 |

- The vertical lines, when present, estimate where each index's measured bytes/key would equal the detected effective cache size. They assume the measured bytes/key remains constant as the dataset grows.
- A latency change near an estimated threshold is not proof of a cache-miss effect. Use repeated runs and available hardware counters to test that mechanism.

### Direct cache counters

| Dataset | Setup | Workload | LLC loads | LLC load misses | Misses / load | Status |
| --- | --- | --- | --- | --- | --- | --- |
| all measured datasets | Setups 2 and 3 | point and range | n/a | n/a | n/a | unavailable_not_linux |

## Amdahl ceiling

| Dataset | n | Native mean ns | SELECT ? mean ns | x proxy | Ceiling proxy | PGM ε=64 mean ns | Native/PGM |
| --- | --- | --- | --- | --- | --- | --- | --- |
| uniform_dense_1000000 | 1,000,000 | 1,385.24 | 78.71 | 0.9432 | 17.60 | 425.72 | 3.25 |
| data/fb_200M_uint64 | 1,000,000 | 1,438.17 | 78.26 | 0.9456 | 18.38 | 434.52 | 3.31 |
| data/osm_dc_nodes.bin | 1,958,269 | 1,708.30 | 78.13 | 0.9543 | 21.86 | 426.82 | 4.00 |
| data/wiki_ts_5M_uint64 | 1,000,000 | 3,415.89 | 78.91 | 0.9769 | 43.29 | 1,598.90 | 2.14 |

The current Amdahl `x` is a baseline-subtraction proxy: `x = (native indexed query mean − SELECT ? mean) / native indexed query mean`. SQLite does not expose portable per-statement time split into index lookup versus VDBE/planning, so this is not a direct internal phase timer. Any measured speedup above this proxy ceiling must be investigated rather than accepted.

## Applied workloads and limitations

| Applied dataset/workload | Setup | ε | n keys | Point p50 (ns) | Point p99 (ns) | Range p50 (ns) | Range p99 (ns) | Index (B) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| data/osm_dc_nodes.bin | binary | 0 | 1,958,269 | 417 | 1,208 | 25,209 | 1,064,040 | 0 |
| data/osm_dc_nodes.bin | btree | 0 | 1,958,269 | 500 | 1,166 | 25,084 | 1,057,540 | 36,351,168 |
| data/osm_dc_nodes.bin | pgm_eps16 | 16 | 1,958,269 | 375 | 708 | 24,792 | 1,057,880 | 213,216 |
| data/osm_dc_nodes.bin | pgm_eps64 | 64 | 1,958,269 | 417 | 916 | 24,958 | 1,061,920 | 58,872 |
| data/osm_dc_nodes.bin | pgm_eps256 | 256 | 1,958,269 | 459 | 1,125 | 24,875 | 1,046,120 | 17,128 |
| data/osm_dc_nodes.bin | pgm_eps1024 | 1024 | 1,958,269 | 541 | 1,333 | 25,209 | 1,057,790 | 6,536 |
| data/osm_dc_nodes.bin | native_sqlite | 0 | 1,958,269 | 1,667 | 3,458 | 43,958 | 1,761,290 | 27,389,952 |
| osm_dc_route_clustered | pgm_eps64 | 64 | 1,958,269 | 167 | 625 | 27,708 | 29,209 | 58,872 |
| data/wiki_ts_5M_uint64 | binary | 0 | 1,000,000 | 458 | 1,375 | 20,334 | 544,375 | 0 |
| data/wiki_ts_5M_uint64 | btree | 0 | 1,000,000 | 458 | 1,333 | 20,417 | 545,917 | 18,422,720 |
| data/wiki_ts_5M_uint64 | pgm_eps16 | 16 | 1,000,000 | 416 | 1,083 | 20,417 | 548,667 | 36,944 |
| data/wiki_ts_5M_uint64 | pgm_eps64 | 64 | 1,000,000 | 458 | 1,292 | 20,333 | 546,084 | 10,432 |
| data/wiki_ts_5M_uint64 | pgm_eps256 | 256 | 1,000,000 | 500 | 1,500 | 20,292 | 545,166 | 2,048 |
| data/wiki_ts_5M_uint64 | pgm_eps1024 | 1024 | 1,000,000 | 500 | 1,666 | 20,416 | 545,791 | 560 |
| data/wiki_ts_5M_uint64 | native_sqlite | 0 | 1,000,000 | 1,416 | 3,667 | 33,208 | 864,291 | 13,033,472 |

- Offline navigation: Washington, D.C. Geofabrik node coordinates, with clustered point lookups taken from actual OSM way node-reference sequences and contiguous node-ID range blocks. All 100,000 route lookups were checked against source coordinates; all 10,000 range-result cardinalities were checked against the sorted source keys. Raw route and range CSVs include hits/rows and per-query times.
- The second applied workload uses SOSD Wikipedia timestamps for read-only timestamp lookups and ranges. Payloads are generated row ordinals because the SOSD key file contains keys only. The project brief did not specify another applied domain, so this is a documented time-series proxy rather than a reconstruction of an unstated workload.
- No writes are supported by the virtual table (`xUpdate == nullptr`); no WAL, persistence, crash recovery, dynamic index, or write path is implemented. Native SQLite fixture population/index creation is setup work and excluded from timed read-only queries.
- Hardware-counter note: Host OS is Darwin/macOS (arm64); Linux perf_events (perf stat LLC-load-misses) is not supported by the XNU kernel. Direct LLC miss confirmation is available only when supported and permitted by the host.
- Full per-query latency files in each run's `raw/` directory are intentionally Git-ignored because they can be large; see `README.md` for their location and handoff guidance. The compact per-run summaries and machine metadata remain in the result directories.
- Timings describe the recorded host and should not be generalized across machines. SOSD files may be rank-sampled to fit available memory; each result records the actual key count.
- Setup 2 uses STX B+tree rather than SQLite's private internal B-tree implementation; treat Setup 2 vs 4 as a practical B-tree-family comparison, not pure interface overhead.

## Run-specific observations

- **cache_100000000:** An auxiliary post-run `vm_stat` check on this host reported about 1.78 GiB of swap in use. The benchmark does not capture swap activity during each query, so this observation is context for the 100M-key latency outlier, not proof that swapping caused it. Do not attribute the latency increase to cache behavior without additional measurements.

## Reproduction

See `README.md` for clean-checkout setup, dependency and data downloads, experiment commands, and raw per-query CSV details.

A separate Windows study measures the cost of choosing among binary search, a sparse index, and PGM on one set of OSM ways and deploying the choice on different ways. It reports calibration, fresh index construction and coordinate lookups for 84 paired trials. [Held-out highway results and reproduction](README.md#choosing-an-index-on-held-out-openstreetmap-ways)
