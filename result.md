# PGM-index in SQLite: results and interpretation

## Executive summary

The evidence is encouraging for the project's primary question: **PGM can
substantially reduce index memory while remaining competitive on read
latency**. On the 1M-key Facebook sample, ε=64 PGM used 3,080 bytes for its
index, versus about 18.6 MB for the in-memory B+tree strategy. Native
SQLite's secondary-index pages occupied about 45% of measured table-plus-index
page space. In these runs, PGM point-lookups were also faster than native
SQLite's indexed point-lookups.

These are measured outcomes, not a claim that PGM is universally faster.
The PGM/B+tree memory structures and SQLite page accounting are not
byte-for-byte equivalent, and timing depends on the machine, data
distribution, and workload.

### Headline: 1M Facebook-key sample

| Host | Setup 2 index (B) | Setup 3 ε=64 index (B) | Setup 2 / Setup 3 | Native SQLite index pages (B) | Native index / table+index pages | PGM p50 / native p50 (ns) | Native / PGM mean |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| macOS, Apple M1 | 18,563,040 | 3,080 | 6,027× | 14,987,264 | 45.18% | 417 / 1,417 | 3.31× |
| Ubuntu 24.04.5, GCP | 18,563,040 | 3,080 | 6,027× | 14,987,264 | 45.18% | 770 / 3,055 | 3.81× |

The 45.18% figure confirms and slightly raises the earlier 42.5% framing for
this Facebook sample. PGM's 3,080 bytes are the library-reported learned-index
size; Setup 2's bytes describe its in-memory tree. SQLite's index figure is
the `dbstat` page size. The 6,027× comparison is between the two in-memory
index strategies; comparing PGM bytes directly to SQLite pages gives a
different accounting basis.

### Total footprint on the Facebook sample

| Host | Representation | Data/table bytes | Index bytes | Total bytes | Index / total |
| --- | --- | ---: | ---: | ---: | ---: |
| macOS | Setup 2, logical arrays + B+tree | 16,000,000 | 18,563,040 | 34,563,040 | 53.71% |
| macOS | Setup 3 ε=64, logical arrays + PGM | 16,000,000 | 3,080 | 16,003,080 | 0.019% |
| macOS | Setup 4, SQLite `dbstat` pages | 18,182,144 | 14,987,264 | 33,169,408 | 45.18% |
| Ubuntu | Setup 2, logical arrays + B+tree | 16,000,000 | 18,563,040 | 34,563,040 | 53.71% |
| Ubuntu | Setup 3 ε=64, logical arrays + PGM | 16,000,000 | 3,080 | 16,003,080 | 0.019% |
| Ubuntu | Setup 4, SQLite `dbstat` pages | 18,182,144 | 14,987,264 | 33,169,408 | 45.18% |

The first two rows in each host use in-memory logical key/value arrays as the
data base; the SQLite row uses actual database pages. The PGM layout therefore
shows the very small marginal cost of its index, while the total columns should
not be treated as identical physical representations.

### Facebook workload by lookup strategy

These tables include the same 1M-key Facebook sample and make the strategy
comparison explicit. Range p99 is high because the workload includes ranges
with large result sets; range latency is increasingly dominated by returning
those rows rather than finding the first key.

| macOS strategy | Point p50 / p95 / p99 (ns) | Point mean (ns) | Range p50 / p95 / p99 (ns) | Index bytes |
| --- | ---: | ---: | ---: | ---: |
| Binary search | 417 / 750 / 1,000 | 463.32 | 20,083 / 421,750 / 551,834 | 0 |
| STX B+tree | 458 / 708 / 1,000 | 475.12 | 19,834 / 417,208 / 545,416 | 18,563,040 |
| PGM ε=16 | 416 / 625 / 875 | 413.59 | 19,666 / 416,833 / 545,625 | 41,392 |
| PGM ε=64 | 417 / 708 / 1,000 | 434.53 | 19,625 / 416,709 / 546,083 | 3,080 |
| PGM ε=256 | 458 / 791 / 1,083 | 468.16 | 19,750 / 416,458 / 546,041 | 296 |
| PGM ε=1024 | 459 / 875 / 1,208 | 509.96 | 19,917 / 416,458 / 544,208 | 104 |
| Native SQLite | 1,417 / 2,084 / 3,041 | 1,438.17 | 32,375 / 659,833 / 858,958 | 14,987,264 |

| Ubuntu strategy | Point p50 / p95 / p99 (ns) | Point mean (ns) | Range p50 / p95 / p99 (ns) | Index bytes |
| --- | ---: | ---: | ---: | ---: |
| Binary search | 929 / 1,353 / 1,722 | 1,010.15 | 39,326 / 795,054 / 1,079,740 | 0 |
| STX B+tree | 1,056 / 1,521 / 1,927 | 1,135.92 | 39,996 / 802,913 / 1,080,410 | 18,563,040 |
| PGM ε=16 | 700 / 1,014 / 1,270 | 762.25 | 39,357 / 794,308 / 1,080,020 | 41,392 |
| PGM ε=64 | 770 / 1,121 / 1,438 | 834.59 | 38,943 / 786,460 / 1,070,450 | 3,080 |
| PGM ε=256 | 870 / 1,284 / 2,444 | 949.31 | 39,153 / 793,852 / 1,079,440 | 296 |
| PGM ε=1024 | 936 / 1,344 / 1,732 | 1,021.53 | 38,980 / 792,893 / 1,082,770 | 104 |
| Native SQLite | 3,055 / 3,859 / 5,261 | 3,180.22 | 70,882 / 1,427,580 / 1,924,900 | 14,987,264 |

## Test conditions

Both full runs used SQLite 3.46.1, static `pgm::PGMIndex`, 1,000,000 point
queries, and 10,000 range queries per applicable setup. Correctness was
checked before timing against linear-scan ground truth on a 100K-key subset
with 10,000 point and 10,000 range checks.

| Run | Detected machine | Cache used for crossover estimate | Datasets |
| --- | --- | --- | --- |
| macOS | Apple M1; 8 physical / 8 logical cores; 8 GiB RAM; Darwin 27.0.0 arm64 | No separate L3 exposed; 12 MiB shared P-cluster L2 used as the effective threshold | Dense; Facebook SOSD; `wiki_ts_5M_uint64`; Washington, D.C. OSM |
| Ubuntu 24.04.5 | GCP `e2-custom-4-8192`; 4 configured vCPUs and 8 GiB configured RAM; guest detected 2 physical / 4 logical CPUs; 7.75 GiB RAM; Intel Xeon @ 2.20 GHz | 55 MiB L3, detected from Linux sysfs | Dense; Facebook SOSD; `wiki_ts_200M_uint64`; Washington, D.C. OSM |

The SOSD datasets were rank-sampled to 1M keys for the primary comparisons.
The OSM extract yielded 1,958,269 nodes on macOS and 1,970,928 on Ubuntu.
The Wikipedia source size also differed between runs, so cross-host latency
comparisons are contextual rather than controlled same-hardware comparisons.

All 31 recorded macOS validation rows and all 47 Ubuntu validation rows passed.
The OSM route and range workloads also passed their source-data checks. The
virtual-table write checks rejected all 50 macOS and 80 Ubuntu attempts
without changing SQLite's change counter; timed query workloads reported zero
writes on both hosts.

## Main setup comparison

Setup 0 is the dense arithmetic floor; Setup 1 is binary search; Setup 2 is
the STX in-memory B+tree; Setup 3 is PGM; Setup 4 is a regular SQLite table
with its native index. For the dense 1M-key workload, mean point latency was:

| Host | Setup 0 floor (ns) | Setup 1 binary (ns) | Setup 2 STX B+tree (ns) | Setup 3 ε=64 PGM (ns) | Setup 4 native SQLite (ns) | Setup 3 − Setup 0 (ns) | Setup 3 − Setup 1 (ns) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| macOS | 274.43 | 827.01 | 484.45 | 425.72 | 1,385.24 | +151.29 | −401.29 |
| Ubuntu | 609.72 | 1,030.38 | 1,135.34 | 802.48 | 3,264.30 | +192.76 | −227.90 |

Negative differences mean Setup 3 was faster. On both hosts PGM added a
measurable search cost over the arithmetic floor, yet was faster than binary
search in this dense test. The floor is deliberately idealized, and the dense
key distribution produces especially compact PGM indexes; the real-data
results below are the more informative space comparison.

The full requested dense-workload decomposition uses mean nanoseconds per
query; each delta is left setup minus right setup:

| Host | Comparison | Point Δ (ns) | Range Δ (ns) |
| --- | --- | ---: | ---: |
| macOS | Setup 1 − Setup 0 | +552.59 | +2,717.80 |
| macOS | Setup 3 ε=64 − Setup 0 | +151.29 | −1,780.90 |
| macOS | Setup 3 ε=64 vs Setup 1 | −401.29 | −4,498.70 |
| macOS | Setup 2 vs Setup 4 | −900.79 | −51,642.50 |
| macOS | Setup 3 ε=64 vs Setup 4 | −959.52 | −52,231.30 |
| Ubuntu | Setup 1 − Setup 0 | +420.66 | +4,492.00 |
| Ubuntu | Setup 3 ε=64 − Setup 0 | +192.76 | −488.00 |
| Ubuntu | Setup 3 ε=64 vs Setup 1 | −227.90 | −4,980.00 |
| Ubuntu | Setup 2 vs Setup 4 | −2,128.96 | −128,239.00 |
| Ubuntu | Setup 3 ε=64 vs Setup 4 | −2,461.82 | −132,050.00 |

The recorded values are sample means from the benchmark runs. Small deltas
should be interpreted cautiously: repeated trials with randomized setup order
are the natural next step for distinguishing small effects from measurement
variation, especially for range scans where returned-row work dominates.

Setup 2 is STX's B+tree, not SQLite's private B-tree implementation.
Accordingly, Setup 2 versus Setup 4 is a useful B-tree-family comparison, not
a pure measurement of virtual-table interface overhead.

## ε space/latency trade-off

The following sweep uses the 1M-key Facebook sample. Point and range
percentiles are per-query latencies in nanoseconds; index size is reported by
the PGM library.

### macOS

![macOS PGM index size by epsilon](docs/figures/macos/pgm_space_vs_epsilon.png)
![macOS PGM latency by epsilon](docs/figures/macos/pgm_latency_vs_epsilon.png)

| ε | Index bytes | Point p50 / p99 (ns) | Range p50 / p99 (ns) |
| ---: | ---: | ---: | ---: |
| 16 | 41,392 | 416 / 875 | 19,666 / 545,625 |
| 64 | 3,080 | 417 / 1,000 | 19,625 / 546,083 |
| 256 | 296 | 458 / 1,083 | 19,750 / 546,041 |
| 1024 | 104 | 459 / 1,208 | 19,917 / 544,208 |

### Ubuntu 24.04.5

![Ubuntu PGM index size by epsilon](docs/figures/ubuntu/pgm_space_vs_epsilon.png)
![Ubuntu PGM latency by epsilon](docs/figures/ubuntu/pgm_latency_vs_epsilon.png)

| ε | Index bytes | Point p50 / p99 (ns) | Range p50 / p99 (ns) |
| ---: | ---: | ---: | ---: |
| 16 | 41,392 | 700 / 1,270 | 39,357 / 1,080,020 |
| 64 | 3,080 | 770 / 1,438 | 38,943 / 1,070,450 |
| 256 | 296 | 870 / 2,444 | 39,153 / 1,079,440 |
| 1024 | 104 | 936 / 1,732 | 38,980 / 1,082,770 |

Increasing ε from 16 to 1024 shrank this PGM index by about 398× on both
hosts. Point p50 rose modestly on macOS and more visibly on the slower Ubuntu
host; ranges scan the returned keys, so their latency distributions change
little with ε. This is the expected useful trade: a much smaller routing
structure for a workload-dependent lookup cost. The near-constant 48-byte
indexes in the dense arithmetic case are a property of that input, not a
general expectation for real keys.

## Real-data point and range workloads

The table compares PGM ε=64 with native SQLite on the two applied data sets.
The Wikipedia source differs between runs; the OSM extract also contains a
slightly different number of nodes.

| Host | Dataset / n | PGM point p50 / p99 (ns) | Native point p50 / p99 (ns) | PGM range p50 (ns) | Native range p50 (ns) | PGM index (B) | Native SQLite index pages (B) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| macOS | OSM / 1,958,269 | 417 / 916 | 1,667 / 3,458 | 24,958 | 43,958 | 58,872 | 27,389,952 |
| Ubuntu | OSM / 1,970,928 | 863 / 2,500 | 3,559 / 9,694 | 51,860 | 106,826 | 59,448 | 27,594,752 |
| macOS | Wikipedia / 1,000,000 | 458 / 1,292 | 1,416 / 3,667 | 20,333 | 33,208 | 10,432 | 13,033,472 |
| Ubuntu | Wikipedia / 1,000,000 | 822 / 1,469 | 3,048 / 5,983 | 39,081 | 71,099 | 7,360 | 13,033,472 |

The route-shaped OSM workload used actual way-node references rather than
uniform random IDs. PGM ε=64 p50 was 167 ns on macOS and 430 ns on Ubuntu for
those clustered lookups; the corresponding range p50 values were 27,708 ns
and 61,679 ns. These applied results reinforce the point-read and index-space
signal while retaining the expected host dependence.

### Native SQLite index share

The values below come from `dbstat`; the denominator is the measured native
table-plus-index page footprint.

| Host | Dataset | Native index pages (B) | Table + index pages (B) | Index / total |
| --- | --- | ---: | ---: | ---: |
| macOS | Dense, 1M keys | 12,001,280 | 27,209,728 | 44.11% |
| macOS | Facebook, 1M keys | 14,987,264 | 33,169,408 | 45.18% |
| macOS | OSM, 1,958,269 nodes | 27,389,952 | 96,301,056 | 28.44% |
| macOS | Wikipedia, 1M keys | 13,033,472 | 29,286,400 | 44.50% |
| Ubuntu | Dense, 1M keys | 12,001,280 | 27,209,728 | 44.11% |
| Ubuntu | Facebook, 1M keys | 14,987,264 | 33,169,408 | 45.18% |
| Ubuntu | OSM, 1,970,928 nodes | 27,594,752 | 96,980,992 | 28.45% |
| Ubuntu | Wikipedia, 1M keys | 13,033,472 | 29,286,400 | 44.50% |

For virtual-table setups, the data component is the logical in-memory key
and value arrays, with the strategy's measured index size added. Native
SQLite uses actual database pages. These total-footprint calculations are
informative, but their representations differ; index-byte comparisons are
the more direct comparison.

## Cache-crossover investigation

The estimate is the number of keys at which measured index bytes per key
would equal the host's effective last-level/shared-cache size. It is a linear
projection, not an observed cache event.

| Host | Effective cache | Setup 2 B+tree projected crossing | Setup 3 ε=64 PGM projected crossing |
| --- | ---: | ---: | ---: |
| macOS | 12,582,912 B | 677,867 keys | 304,881,820 keys |
| Ubuntu | 57,671,680 B | 3,106,890 keys | 1,397,375,009 keys |

![macOS cache-crossover sweep](docs/figures/macos/cache_crossover.png)
![Ubuntu cache-crossover sweep](docs/figures/ubuntu/cache_crossover.png)

| n keys | macOS B+tree index / p50 (B / ns) | macOS PGM index / p50 (B / ns) | Ubuntu B+tree index / p50 (B / ns) | Ubuntu PGM index / p50 (B / ns) |
| ---: | ---: | ---: | ---: | ---: |
| 100,000 | 1,856,960 / 250 | 136 / 250 | 1,856,960 / 740 | 136 / 590 |
| 500,000 | 9,282,096 / 375 | 840 / 250 | 9,282,096 / 910 | 840 / 762 |
| 1,000,000 | 18,563,040 / 458 | 3,080 / 375 | 18,563,040 / 1,024 | 3,080 / 769 |
| 5,000,000 | 92,813,312 / 542 | 63,440 / 541 | 92,813,312 / 1,362 | 63,440 / 920 |
| 10,000,000 | 185,625,744 / 584 | 205,736 / 542 | 185,625,744 / 1,413 | 205,736 / 998 |
| 25,000,000 | 464,063,584 / 666 | 803,496 / 583 | 464,063,584 / 1,561 | 803,496 / 1,132 |
| 49,999,999 | 928,126,288 / 1,042 | 1,918,504 / 625 | 928,126,288 / 1,553 | 1,918,504 / 1,089 |
| 99,999,998 | 1,856,251,152 / 5,708 | 4,127,144 / 667 | 1,856,251,152 / 1,720 | 4,127,144 / 1,166 |

On macOS, Setup 2 p50 rose 1.22× between the nearest measurements around its
projected crossing (500K and 1M keys), while PGM stayed much smaller through
the measured 100M-key maximum. At 100M keys, the observed B+tree p50 was
5,708 ns versus 667 ns for PGM. This is a scale-dependent latency result,
not by itself proof that cache misses caused the difference.

On Ubuntu, Setup 2 p50 rose 1.33× between 1M and 5M keys, around its
projected crossing. Across the full sweep, its p50 increased 2.32×, versus
1.98× for PGM. At 100M keys the PGM index was about 4.1 MB, still well below
the detected 55 MiB L3, while the B+tree index was about 1.86 GB. These
trends are consistent with the space advantage helping at larger sizes, but
latency alone cannot establish that cache misses caused the difference.

The cache crossover is a projection based on measured bytes per key, not a
hard cache boundary. Cache associativity, shared-cache contention, memory
layout, and query locality all affect where latency changes become visible.
Direct LLC-event measurements and repeated trials would be the next way to
test cache-miss causality more precisely.

## Amdahl analysis

`x` is the fraction estimated by subtracting a `SELECT ?` baseline from native
indexed-query mean time. The ceiling is `1 / (1 - x)`; since SQLite does not
provide a portable phase timer for index lookup versus VDBE/planning, this is
a proxy rather than an instrumented internal split.

| Host | Dataset | Native mean (ns) | `x` proxy | Ceiling proxy | PGM ε=64 mean (ns) | Native / PGM |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| macOS | Dense | 1,385.24 | 0.9432 | 17.60× | 425.72 | 3.25× |
| macOS | Facebook | 1,438.17 | 0.9456 | 18.38× | 434.53 | 3.31× |
| macOS | OSM | 1,708.30 | 0.9543 | 21.86× | 426.82 | 4.00× |
| macOS | Wikipedia | 3,415.89 | 0.9769 | 43.29× | 1,598.90 | 2.14× |
| Ubuntu | Dense | 3,264.30 | 0.9459 | 18.48× | 802.48 | 4.07× |
| Ubuntu | Facebook | 3,180.22 | 0.9414 | 17.06× | 834.59 | 3.81× |
| Ubuntu | OSM | 3,843.90 | 0.9513 | 20.54× | 935.68 | 4.11× |
| Ubuntu | Wikipedia | 3,195.84 | 0.9500 | 20.01× | 883.08 | 3.62× |

No observed native/PGM mean speedup exceeded its corresponding proxy
ceiling. The consistent positive ratios are encouraging, but the proxy does
not replace an engine-level phase measurement.

## Further questions

The current evidence supports continued evaluation of PGM for static or
read-mostly workloads where index memory matters. The next useful research
steps are to:

- test additional real key distributions, including duplicate-heavy,
  highly skewed, and distribution-shifted data;
- evaluate update/rebuild economics and index construction time when a
  deployment's data is not immutable;
- measure workloads with different point-to-range mixes, payload sizes, and
  query locality;
- repeat trials with randomized setup order on more CPU/cache designs, and
  extend the size sweep beyond the predicted PGM cache crossing where
  practical;
- measure the complete memory budget, including SQLite table representation,
  payload storage, allocator overhead, and process-level memory;
- evaluate concurrent readers and application-specific integration overhead
  in a production-style workload.

These are generalization and deployment questions, not evidence against the
space reductions measured here. The implementation remains intentionally
read-only and in-memory; writes, durability, WAL, and recovery are outside its
scope.

## Artifact notes

The complete per-query latency CSVs from the Ubuntu run are retained locally
under `results/experiment_ubuntu24_gcp_4v_8gb/` and intentionally excluded
from Git because they total about 3.49 GiB. They can be regenerated by
rerunning the commands in README.md. This report preserves the measured summary
values, and the six referenced plots are checked in under `docs/figures/`.
