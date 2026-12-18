"""Local serial continuation. Keep original rank-4m raw results unchanged."""
from pathlib import Path
import json
import os
import subprocess
import sys
from datetime import datetime

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT / 'scripts'))
from summarize_batches import report
from run_metadata_study import file_hash

old = ROOT/'results'/'rank-4m'/'serial'
full = HERE/'serial-full'/'duckdb'
short = [HERE/group/e for group in ('serial-short', 'b32', 'b512')
         for e in ('sqlite', 'postgres', 'duckdb')]


def publish():
    long = [old/'sqlite', old/'postgres']
    if full.is_dir():
        long.append(full)
    doc = report(short, long)
    output = HERE/'RESULTS.ko.md'
    temp = HERE/'RESULTS.ko.pending'
    temp.write_text(doc, encoding='utf-8')
    temp.replace(output)
    print(datetime.now().isoformat(), 'verified', len(long), 'long scalar runs', flush=True)


if __name__ == '__main__':
    if sys.argv[1:] == ['--publish']:
        publish()
    elif sys.argv[1:] == ['--measure']:
        base = ROOT/'build'/'batch-baseline'
        manifest = json.loads((HERE/'serial-short'/'duckdb'/'run.json').read_text())
        if manifest['exe_sha256'] != file_hash(base/'reuse_duckdb.exe'):
            raise RuntimeError('Original scalar executable differs')
        schedule = json.loads((old/'sqlite'/'run.json').read_text())
        assert schedule['jobs'] == 1 and schedule['seed'] == 93200 and schedule['repeats'] == 6
        cmd = [sys.executable, '-B', '-u', 'scripts/run_budget_study.py',
               '--engine', 'duckdb', '--datasets', 'all', '--build-dir', str(base),
               '--model-dir', 'results/estimator-v2/models/duckdb', '--rank-dir', 'results/rank-v3/filtered',
               '--seed', '93200', '--repeats', '6', '--jobs', '1', '--horizons',
               ','.join(map(str, schedule['horizons'])), '--output-dir', str(full)]
        print(datetime.now().isoformat(), 'starting scalar DuckDB', os.getpid(), flush=True)
        subprocess.run(cmd, check=True)
        publish()
    else:
        raise SystemExit('Specify --measure or --publish')
