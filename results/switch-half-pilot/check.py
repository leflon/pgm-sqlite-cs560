from pathlib import Path
import csv, json, time, os, hashlib, subprocess, sys
out=Path(__file__).resolve().parent
root=out.parent.parent
os.chdir(root)
def sha(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()
def read(p):
 with p.open(encoding='utf-8-sig')as f:return list(csv.DictReader(f))
def models():
 base=Path('models/rank-rbs/rank.tsv')
 assert sha(base)==json.loads(Path('results/mae-all/sqlite/run.json').read_text())['model_sha256']
 rows=[]
 for r in list(csv.reader(base.open(),delimiter='\t')):
  # Only the ONLINE arm is analyzed. Multiplying predicted setup and its MAE by 0.5
  # scales every threshold and net-benefit test, with no change to actual setup billing.
  if r[0].endswith('_setup'):r[1:]=[str(float(x)*.5)for x in r[1:]]
  if r[0].endswith('_mae'):r[1]=str(float(r[1])*.5)
  rows.append(r)
 half=out/'half.tsv'
 if not half.exists():half.write_text(''.join('\t'.join(r)+'\n'for r in rows),encoding='ascii')
 assert list(csv.reader(half.open(),delimiter='\t'))==rows
 return {'v3':base,'half':half}
def run(db,idx,upto):
 m=models()
 meta=json.loads(Path('results/mae-all',db,'run.json').read_text(encoding='utf8'))
 app=Path('build','postgres-release' if db=='postgres' else 'engine-release','reuse_'+db+'.exe').resolve()
 assert sha(app)==meta['exe_sha256']
 seed=101400+idx*8
 env=os.environ.copy()
 if db=='postgres':
  pg=Path('build/pg17/pgsql/bin').resolve()
  mod=app.with_name('pgm_reuse_backend.dll')
  assert sha(mod)==meta['module_sha256']
  env.update(PGHOST='127.0.0.1',PGPORT='56560',PGDATABASE='postgres',PGUSER='postgres',PGPASSFILE=str(Path('build/pg17/bench/pgpass').resolve()),PGCONNECT_TIMEOUT='4',PATH=str(pg)+os.pathsep+env['PATH'],PGM_POSTGRES_MODULE=str(mod))
  assert Path(subprocess.check_output([pg/'psql.exe','-XAtw','-c','show data_directory'],env=env,text=True).strip()).resolve()==Path('build/pg17/bench/data').resolve()
 # Median original switch at 69k. Preserve original checkpoints, add 25K and 50K.
 hh=[10240,25088,50176,100352]
 horizons=[h for h in hh if h<=upto]
 assert horizons[-1]==upto
 for j,(d,src) in enumerate(meta['datasets'].items()):
  order=['v3','half']
  if (j+idx)%2:order.reverse()
  for mode in order:
   dest=out/'matched'/db/str(idx)/d/mode
   if (dest/'rank_online.csv').exists():continue
   dest.parent.mkdir(parents=True,exist_ok=True)
   cmd=[app,'--source',src,'--rows','1000000','--rank-model',m[mode].resolve(),'--rank-online','paired','--seed',str(seed),'--repeats','4','--batch-size','512','--horizons',','.join(map(str,horizons)),'--output-dir',dest]
   if d in ('books','osm_cellids'):cmd.extend(['--center-unsigned','1'])
   t=time.monotonic()
   with dest.with_suffix('.log').open('w',encoding='utf8')as f:
    f.write(' '.join(map(str,cmd))+'\n')
    f.flush()
    subprocess.run(cmd,env=env,stdout=f,stderr=subprocess.STDOUT,check=True,timeout=180)
   print(db,idx,d,mode,round(time.monotonic()-t,2),flush=True)
  def load(mode):
   return {(r['cap_bytes'],r['eval_seed'],r['queries'],r['policy']):r for r in read(out/'matched'/db/str(idx)/d/mode/'rank_online.csv')}
  a,b=map(load,['v3','half'])
  assert len(a)==len(b)==60*len(horizons)
  for k,r in a.items():
   assert r['checksum']==b[k]['checksum'] and r['statements']==b[k]['statements']
   if k[3]!='known':assert r['run_order']==b[k]['run_order'],(k,r,b[k])
   for x in (r,b[k]):
    assert int(x['index_bytes'])<=int(k[0]) and int(x['total_ns'])==sum(int(x[f])for f in ('decision_ns','read_ns','setup_ns'))
if __name__=='__main__':
 for db in sys.argv[1].split(','):
  for idx in map(int,sys.argv[2].split(',')):run(db,idx,int(sys.argv[3]))
