# Index selection results

We ran batched SQL lookups in SQLite, DuckDB and PostgreSQL on sorted, read-only samples from Facebook, Wikipedia, Books and OSM CellIDs. Each auxiliary index had a budget of 4, 8, 16, 32 or 64 KiB. The sorted array was separate.

Positive percentages mean less total time than the baseline. We calculate each percentage as `100 × (1 − sum(method time) / sum(baseline time))` across matched runs. Total time includes index setup, SQL reads and any selection and switching costs.

## 1. Fixed search methods

On 1M rows at 16M lookups, RBS saved time over Sparse in all three engines when aggregated across all 20 dataset and budget combinations. PGM fit in 14 of those combinations. The last two columns compare RBS and PGM over that same subset.

| Engine | RBS vs Sparse, all 20 | RBS vs Sparse, shared 14 | PGM vs Sparse, shared 14 |
| --- | ---: | ---: | ---: |
| SQLite | +7.44% | +10.41% | +2.30% |
| DuckDB | +6.24% | +9.66% | +4.73% |
| PostgreSQL | +10.17% | +12.90% | +4.03% |

Each setting had four repeats. See the [per-setting measurements](rank-rbs-16m/tables/cells.csv) and [fixed-method study](rank-rbs-16m/RESULTS.ko.md). The selector in that study knew the final lookup count.

## 2. Online selection vs fixed RBS

The size-aware estimator started with Binary and could switch at SQL batch boundaries. It did not know the final lookup count. The percentages below pool the three engines, four datasets, five budgets and two repeats per table size.

| Rows | 1,024 lookups | 10,240 | 50,176 | 100,352 | 1,000,448 | 16,000,000 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 100K | +0.48% | −4.28% | −2.45% | −0.91% | +0.97% | +0.20% |
| 1M | +12.12% | +2.75% | −6.86% | −6.91% | +1.62% | +2.05% |
| 4M | +27.08% | +6.28% | −14.73% | −9.31% | −3.08% | −0.41% |
| All sizes | +15.35% | +2.78% | −10.28% | −7.16% | −1.27% | +0.27% |

Each column is a cumulative checkpoint in the same session. Delaying index construction helped early. By 100K lookups, fixed RBS led at every table size. At 16M lookups, the two policies were close overall.

See the [full analysis](size-16m/README.ko.md), [all 12 checkpoints and ablation](size-16m/RESULTS.ko.md), and [raw timings and switch logs](size-16m/eval/). The [six-size study](size-study/README.ko.md) includes intermediate table sizes through 400K lookups.

## Reading and reproducing the results

The [original SQLite report](../result.md) covers the initial virtual-table experiment. Other directories contain separate runs, including [batch-size tests](batched/RESULTS.ko.md) and [sampling sensitivity](online/AUDIT.ko.md). Their models, workloads and baselines vary.

The [experiment guide](../STUDIES.md) covers input preparation and execution. Regenerate dataset binaries locally and choose a fresh output directory for new runs. To validate the archived online measurements against the shorter run without rebuilding the databases, run this command from the repository root.

```sh
python -B results/size-16m/summarize.py --check-progress
```
