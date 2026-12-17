"""Check the two original SOSD archives and extract evenly spaced 1M-key samples."""
import argparse
from array import array
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import sys


# third_party/SOSD/scripts/download.sh publishes hashes of the *decoded* files.
SOURCES = {
    "books": ("y2u3nbanbnbmg7n", "8708eb3e1757640ba18dcd3a0dbb53bc"),
    "osm_cellids": ("j1d4ufn4fyb4po2", "70670bf41196b9591e07d0128a281b9a"),
}
SOURCE_ROWS = 800_000_000
ROWS = 1_000_000
CENTER = 1 << 63
U64 = struct.Struct("<Q")


def sample(stream, count, rows, expected_md5):
    if sys.byteorder != "little" or count < rows or rows < 1:
        raise ValueError("expected little-endian host and 0 < sample size <= input size")
    header = stream.read(U64.size)
    if header != U64.pack(count):
        raise ValueError("unexpected SOSD row count")
    digest = hashlib.md5(header)
    stride = (count + rows - 1) // rows
    keys = array("Q")
    # Keep each block aligned to a stride. No full-size uncompressed copy.
    block_keys = stride * 2048
    for start in range(0, count, block_keys):
        size = min(block_keys, count - start) * U64.size
        block = stream.read(size)
        if len(block) != size:
            raise ValueError(f"truncated SOSD payload near rank {start}")
        digest.update(block)
        keys.extend(memoryview(block).cast("Q")[::stride])
    if stream.read(1) or len(keys) != rows or digest.hexdigest() != expected_md5:
        raise ValueError("SOSD payload length or source MD5 mismatch")
    if any(keys[j] < keys[j-1] for j in range(1, rows)):
        raise ValueError("unsorted SOSD sample")
    distinct = 1 + sum(keys[j] != keys[j-1] for j in range(1, rows))
    lo, hi = keys[0], keys[-1]
    if hi == (1 << 64) - 1:
        raise ValueError("UINT64_MAX maps to the PGM sentinel after centering")
    result = U64.pack(rows) + keys.tobytes()
    info = dict(source_rows=count, source_md5=digest.hexdigest(), rows=rows, stride=stride,
                distinct=distinct, sampled_min=lo, sampled_max=hi, load_offset=CENTER,
                above_default_limit=sum(k >= CENTER - 1 for k in keys),
                sha256=hashlib.sha256(result).hexdigest())
    return result, info


def prepare(name, folder, download):
    try:
        from compression import zstd
    except ImportError:
        import zstandard as zstd  # Python < 3.14
    token, checksum = SOURCES[name]
    source = folder / f"{name}_800M_uint64.zst"
    url = f"https://www.dropbox.com/s/{token}/{source.name}?dl=1"
    if download and not source.exists():
        partial = source.with_suffix(".zst.partial")
        subprocess.run(["curl", "-fL", "--retry", "4", "-C", "-", "-o", str(partial), url], check=True)
        partial.rename(source)
    with zstd.open(source, "rb") as f:
        payload, info = sample(f, SOURCE_ROWS, ROWS, checksum)
    dest = folder / f"{name}_1M_uint64"
    info.update(source=source.name, url=url)
    temp = dest.with_suffix(".partial")
    temp.write_bytes(payload)
    temp.replace(dest)
    dest.with_suffix(".json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    print(dest, info, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parents[1] / "data")
    parser.add_argument("--download", action="store_true", help="fetch missing official archives with curl")
    parser.add_argument("--dataset", choices=SOURCES, action="append", help="default: both")
    args = parser.parse_args()
    args.data_dir.mkdir(parents=True, exist_ok=True)
    for dataset in args.dataset or SOURCES:
        prepare(dataset, args.data_dir, args.download)
