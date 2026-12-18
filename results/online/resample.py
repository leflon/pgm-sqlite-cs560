"""Rebuild the samples for AUDIT.ko.md. From the repository root with Python 3.15,
pass a fresh output directory. Only index_bytes was used in the comparison.
"""
import argparse
from pathlib import Path
import random, subprocess, tempfile, struct, csv, json, hashlib
from array import array
from compression import zstd
from bisect import bisect_left
parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('output',type=Path)
folder=parser.parse_args().output
folder.mkdir(parents=True, exist_ok=False)
exe=Path('build/engine-release/reuse_sqlite.exe')
cfg=json.loads(Path('results/online/sqlite/run.json').read_text())
assert hashlib.sha256(exe.read_bytes()).hexdigest()==cfg['exe_sha256']
for ds,orig in cfg['datasets'].items():
    is800=ds in ('books','osm_cellids')
    source=Path('data')/(ds+'_800M_uint64.zst') if is800 else Path(orig)
    with (zstd.open(source,'rb') if is800 else source.open('rb')) as f:
        n=struct.unpack('<Q',f.read(8))[0]
        N=1000000
        assert n==N*(800 if is800 else 200)
        seeds=[20261217,20261218,20261219]
        sel=[array('I',sorted(random.Random(seed).sample(range(n),N))) for seed in seeds]
        vals=[array('Q') for seed in seeds]
        stride=n//N
        regular=array('Q')
        for begin in range(0,n,2000000):
            block=memoryview(f.read(8*2000000)).cast('Q')
            assert len(block)==2000000
            regular.extend(block[::stride])
            for positions,arr in zip(sel,vals):
                lo,hi=bisect_left(positions,begin),bisect_left(positions,begin+2000000)
                arr.extend(block[i-begin] for i in positions[lo:hi])
        assert not f.read(1)
    for name,arr in zip(['regular',*seeds],[regular,*vals]):
        assert len(arr)==N
        if name=='regular' and is800:assert hashlib.sha256(struct.pack('<Q',N)+arr.tobytes()).hexdigest()==cfg['inputs'][ds]
        out=folder/f'{ds}-{name}'
        with tempfile.NamedTemporaryFile(dir=folder,suffix='.bin',delete_on_close=False) as fp:
            fp.write(struct.pack('<Q',N))
            arr.tofile(fp)
            fp.close()
            if not out.exists():
                cmd=[exe,'--source',fp.name,'--rows',str(N),'--repeats','1','--horizons','512','--calibration-queries','512','--output-dir',out]
                if is800:cmd+=['--center-unsigned','1']
                proc=subprocess.run(cmd,capture_output=True)
                if proc.returncode:raise RuntimeError((proc.returncode,proc.stdout,proc.stderr))
        with (out/'calibration.csv').open() as src:
            r=next(r for r in csv.DictReader(src) if r['candidate']=='pgm64')
        assert int(r['n'])==N
        if name=='regular':
            with (Path('results/rank-rbs-16m/sqlite')/ds/'0'/'candidates.csv').open() as src:
                assert next(q for q in csv.DictReader(src) if q['arm']=='pgm64')['index_bytes']==r['index_bytes']
        print(ds,name,r['index_bytes'],flush=True)
