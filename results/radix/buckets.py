"""Distribution of the RBS correction window for uniform rank queries."""
import csv
from array import array
from collections import Counter
from pathlib import Path
from struct import unpack

HERE = Path(__file__).resolve().parent
FILES = dict(facebook="fb_200M_uint64", wikipedia="wiki_ts_200M_uint64",
             books="books_1M_uint64", osm_cellids="osm_cellids_1M_uint64")


def sample(filename):
    out = array("Q")
    with (HERE.parents[1] / "data" / filename).open("rb") as f:
        size, = unpack("<Q", f.read(8))
        step = (size + 999_999) // 1_000_000
        assert step * 1_000_000 == size
        for _ in range(100):
            a = array("Q")
            a.fromfile(f, step * 10_000)
            out.extend(a[::step])
    assert len(out) == 1_000_000
    assert all(a <= b for a, b in zip(out, out[1:]))
    return out


def percentile(counts, rank):
    for size, weight in sorted(counts.items()):
        rank -= weight
        if rank <= 0:
            return size
    raise AssertionError("invalid rank")


with (HERE / "buckets.csv").open("w", newline="") as out:
    w = csv.writer(out)
    w.writerow(("dataset", "cap_kib", "bits", "occupied", "p50_rows", "p95_rows", "mean_rows"))
    for name, filename in FILES.items():
        keys = sample(filename)
        minimum = keys[0]
        width = (keys[-1] - minimum).bit_length()
        assert width >= 13
        prefix = Counter((v - minimum) >> (width - 13) for v in keys)
        n_first = keys.count(minimum)
        for bits in range(13, 8, -1):
            hist = Counter()
            for bucket, size in prefix.items():
                hist[size] += size
            # The minimum is answered before searching the bucket.
            hist[prefix[0]] -= n_first
            hist[0] += n_first
            assert sum(hist.values()) == len(keys)
            w.writerow((name, 1 << (bits-7), bits, len(prefix), percentile(hist, 500_000),
                        percentile(hist, 950_000), sum(k*v for k, v in hist.items())/len(keys)))
            smaller = Counter()
            for bucket, size in prefix.items():
                smaller[bucket >> 1] += size
            prefix = smaller
