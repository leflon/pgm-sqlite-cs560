"""Run the table-size study through 16M cumulative lookups, one benchmark at a time.

Run from the repo using python -B results/size-16m/reproduce.py with the local
benchmark PostgreSQL server running. Completed jobs with the same configuration
are retained. Start new replications in a fresh output directory.
"""
import datetime, hashlib, json, os, subprocess, sys, time
from pathlib import Path
out = Path(__file__).resolve().parent
root = out.parents[1]
os.chdir(root)
snap = Path('results/size-study/data')
model = Path('models/rank-sizes/rank.tsv')
ref = Path('models/rank-sizes/scaled.tsv')
runs = out / 'eval'
sizes = (100000, 4000000, 1000000)
dbs = {'sqlite': 'build/engine-release', 'duckdb': 'build/engine-release', 'postgres': 'build/postgres-release'}
stops = (1000, 10000, 50000, 100000, 200000, 400000, 1000000, 2000000, 4000000, 8000000, 12000000, 16000000)
env = os.environ.copy()
env.update(PGHOST='127.0.0.1', PGPORT='56560', PGUSER='postgres', PGDATABASE='postgres',
           PGPASSFILE=str(root/'build/pg17/bench/pgpass'), PGCONNECT_TIMEOUT='5', PYTHONDONTWRITEBYTECODE='1',
           PATH=str(root/'build/pg17/pgsql/bin') + os.pathsep + env.get('PATH',''))
def stamp(*args):
    msg = datetime.datetime.now().isoformat(timespec='seconds')+' '+' '.join(map(str,args))
    print(msg, flush=True)
    with (out/'progress.log').open('a', encoding='utf-8') as f:
        print(msg,file=f)
def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def read_json(f):
    return json.loads(f.read_text(encoding='utf-8'))
original = read_json(Path('results/size-study/eval/100000/sqlite/run.json'))
assert sha(model)==original['model_sha256'] and sha(ref)==original['reference_sha256']
assert all(sha(snap/d)==digest for d,digest in original['inputs'].items())
assert original['seed']==97700 and original['repeats']==2 and original['batch_size']==512
for db,b in dbs.items():
    assert (Path(b)/('reuse_'+db+'.exe')).is_file()
for n in sizes:
    for db,b in dbs.items():
        dest = runs/str(n)/db
        args = [sys.executable,'-B','scripts/run_online_study.py','--engine',db,'--build-dir',b,
                '--rows',str(n),'--snapshot-dir',str(snap),'--rank-model',str(model),'--compare-rank',str(ref),
                '--repeats','2','--seed','97700','--batch-size','512','--datasets','all',
                '--horizons',','.join(map(str,stops)),'--output-dir',str(dest)]
        if dest.exists():
            stamp('CHECK', n, db)
        else:
            stamp('START',n,db)
            start = time.monotonic()
            proc = subprocess.run(args, env=env)
            if proc.returncode:
                stamp('FAILED',n,db,proc.returncode)
                sys.exit(proc.returncode)
            stamp('DONE', n, db, round(time.monotonic()-start,1))
        run = read_json(dest/'run.json')
        assert run['engine']==db and run['rows']==n and run['horizons']==[((x+511)//512)*512 for x in stops]
        assert all(run[k]==original[k] for k in ['seed','repeats','batch_size','inputs','model_sha256','reference_sha256'])
        assert run['exe_sha256']==sha(Path(b)/('reuse_'+db+'.exe'))
        assert all((dest/d/'rank_online.csv').is_file() for d in original['inputs'])
stamp('FINISHED')
