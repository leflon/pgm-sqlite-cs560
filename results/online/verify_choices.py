"""Reproduce the decision sensitivity table in AUDIT.ko.md, without timing SQL.
Run from the repository root with the archived training and feature CSV files.
"""
import sys
from pathlib import Path

sys.path.insert(0, 'scripts')
import summarize_online_study as s

root = Path('results/online')
import fit_rank_cost as a, fit_rbs_cost as b, io, csv, hashlib, json
base = [Path('results/rank-v3')/f'training{i}.csv' for i in ('',2,3)]
extras=[Path('results/rank-rbs')/f'profiles{i}.csv' for i in (1,2,3)]
meta=json.loads(Path('models/rank-rbs-v2/fit.json').read_text())
assert [a.file_hash(f) for f in base]==meta['training_sha256']
assert [a.file_hash(f) for f in extras]==meta['rbs']['training_sha256']
def costs(fast):
 samples=a.training_samples(base,fast)
 weights,stats=a.fit(samples,12)
 return weights,stats
weights,st=costs(True)
report,ext=b.calibrate(extras, fast_quartile=False)
buf=io.StringIO()
out=csv.writer(buf,delimiter='\t',lineterminator='\n')
out.writerow(['rank-rbs-v2',1000000,12,st['size_log_offset']])
for k,w in zip(a.TARGETS,weights):out.writerow([k,*w])
out.writerows(ext)
dg=hashlib.sha256(buf.getvalue().encode('ascii')).hexdigest()
print('retrain',dg, 'all identical', all(dg==a.file_hash(root/e/'rank.tsv')==a.file_hash(Path('models/rank-rbs-v2/rank.tsv')) for e in s.DB))
assert dg==meta['rank']['sha256']
import math,collections
from statistics import mean
hist=Path('results/rank-rbs-16m')
wwall,stall=costs(False)
events=s.load(root/'sqlite')[2][0]
def pfx(p):return p.rstrip("0123456789")
# Both studies share the same snapshots. Read the saved feature vectors from
# the earlier sweep. Only the measured PGM allocation determines rejection.
def variants(d,cap,w,stats,margin):
 folder=hist/'sqlite'/d/'0'
 f=s.read_csv(folder/'rank_features.csv')[0]
 preds=dict(zip(a.TARGETS,a.evaluate(w,[float(f[t]) for t in a.FEATURES])))
 t=next(x for x in s.read_csv(folder/'rank.csv') if int(x['cap_bytes'])==cap and x['policy']=='rank')
 sp='sparse'+t["stride"]
 r='rbs'+t['rbs_bits']
 x=[1]+[float(t[k]) for k in b.COLLISIONS]
 rf=dict((row[0],row[1:]) for row in ext)
 def rc(i):return sum(u*v for u,v in zip(x,rf[r+('_seek' if i else '_setup')]))+margin*rf[r+'_mae'][i]
 pgsize=math.exp(preds['log_bytes']+stats['size_log_offset'])
 pc={'binary':(0,0),'pgm64':(preds['pgm64_setup'],preds['pgm64_seek']),sp:(preds[sp+'_setup'],preds[sp+'_seek']),r:(rc(0),rc(1))}
 pgb=int(next(x for x in s.read_csv(folder/'candidates.csv') if x['arm']=='pgm64')['index_bytes'])
 if pgsize>cap: del pc['pgm64']
 active='binary'
 start=0
 changes=[]
 # The 5 fixed caps all select exact training strides, so no interpolation.
 while True:
  thr={k:max(1,math.ceil(max(0,bld)/(pc[active][1]-sk))) for k,(bld,sk) in pc.items() if sk<pc[active][1]}
  if not thr:break
  # Switch before the next full SQL batch after the first crossing.
  n=512*((min(thr.values())+511)//512)
  start+=n
  if start>=16000000:break
  while True:
   k=max((k for k in thr if thr[k]<=n), key=lambda k:n*(pc[active][1]-pc[k][1])-max(0,pc[k][0]),default=active)
   rej=k=='pgm64' and pgb>cap
   changes.append((start,k,int(rej)))
   if not rej:
    active=k
    break
   del pc[k],thr[k]
 return changes
for tag,w,stx,marg in [('actual',weights,st,1),('all',wwall,stall,1),('no margin',weights,st,0),('all no margin',wwall,stall,0)]:
 moves={}
 for k,v in events.items():
  moves[k]=variants(*k,w,stx,marg)
  if tag=='actual':assert moves[k]==[t[:3] for t in v],(k,moves[k],v)
 if tag=='actual':orig=moves
 print(tag,collections.Counter(pfx(v[-1][1]) for v in moves.values()),'different full paths',sum(moves[k]!=orig[k] for k in moves))
 print('PGM',[(d,c//1024,v[-1][0]) for (d,c),v in moves.items() if v[-1][1]=='pgm64'])
 print('final changed',[(d,c//1024,orig[d,c][-1][1],v[-1][1]) for (d,c),v in moves.items() if v[-1][1]!=orig[d,c][-1][1]])
