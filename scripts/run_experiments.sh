#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [[ $# -gt 0 ]]; then
    exec python3 scripts/run_study.py "$@"
fi

POINT_QUERIES="${POINT_QUERIES:-1000000}"
RANGE_QUERIES="${RANGE_QUERIES:-10000}"
VALIDATION_QUERIES="${VALIDATION_QUERIES:-10000}"
CACHE_SIZES="${CACHE_SIZES:-100000 500000 1000000 5000000 10000000 25000000 50000000 100000000}"
read -r -a CACHE_SIZE_LIST <<< "$CACHE_SIZES"
RUN_TAG="${RUN_TAG:-$(date -u +%Y%m%dT%H%M%SZ)}"
RESULTS_ROOT="${RESULTS_ROOT:-results/experiment_${RUN_TAG}}"
REPORT_OUTPUT="${REPORT_OUTPUT:-$RESULTS_ROOT/report.md}"

cmake -S . -B build -DCMAKE_BUILD_TYPE=Release
cmake --build build --parallel
mkdir -p "$RESULTS_ROOT"
printf 'Experiment results: %s\n' "$RESULTS_ROOT"

./build/pgm_sqlite_bench \
    --dataset dense --n 1000000 \
    --point-queries "$POINT_QUERIES" --range-queries "$RANGE_QUERIES" \
    --validation-n 100000 --validation-queries "$VALIDATION_QUERIES" \
    --no-osm --output-dir "$RESULTS_ROOT/dense_1m"

./build/pgm_sqlite_bench \
    --dataset sosd --sosd-path data/fb_200M_uint64 --n 1000000 \
    --point-queries "$POINT_QUERIES" --range-queries "$RANGE_QUERIES" \
    --validation-n 100000 --validation-queries "$VALIDATION_QUERIES" \
    --no-osm --output-dir "$RESULTS_ROOT/fb_1m"

./build/pgm_sqlite_bench \
    --dataset wiki --sosd-path data/wiki_ts_200M_uint64 --n 1000000 \
    --point-queries "$POINT_QUERIES" --range-queries "$RANGE_QUERIES" \
    --validation-n 100000 --validation-queries "$VALIDATION_QUERIES" \
    --no-osm --output-dir "$RESULTS_ROOT/wiki_ts_1m"

# Cross the empirically predicted B-tree cache threshold and the later PGM
# threshold. Uniform-rank sampling retains keys across the full SOSD domain.
for n in "${CACHE_SIZE_LIST[@]}"; do
    ./build/pgm_sqlite_bench \
        --dataset sosd --sosd-path data/fb_200M_uint64 --n "$n" \
        --point-queries "$POINT_QUERIES" --range-queries "$RANGE_QUERIES" \
        --validation-n 100000 --validation-queries "$VALIDATION_QUERIES" \
        --cache-only --no-osm --output-dir "$RESULTS_ROOT/cache_${n}"
done

# OSM core comparison plus the route-shaped 100k real way-node references and
# contiguous-ID range workload, all against the same read-only virtual-table code.
./build/pgm_sqlite_bench \
    --dataset osm --osm-path data/osm_dc_nodes.bin --route-path data/osm_dc_routes.bin \
    --n 0 --point-queries 100000 --range-queries 10000 \
    --validation-n 100000 --validation-queries "$VALIDATION_QUERIES" \
    --output-dir "$RESULTS_ROOT/osm_dc"

python3 scripts/make_report.py \
    --results-root "$RESULTS_ROOT" \
    --output "$REPORT_OUTPUT" \
    --plots-dir "$RESULTS_ROOT/plots"
