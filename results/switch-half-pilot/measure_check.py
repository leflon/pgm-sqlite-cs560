from pathlib import Path
import csv, statistics as st, json, sys
base=Path(__file__).resolve().parent/'matched'
def read(p):
 with p.open(encoding='utf8')as f:return list(csv.DictReader(f))
def gain(a,b):return 100*(1-a/b)
ds=('facebook','wikipedia','books','osm_cellids')
caps=(4,8,16,32,64)
def analyze(db):
 data={}
 events={}
 for i in (0,1):
  for d in ds:
   for mode in ('v3','half'):
    p=base/db/str(i)/d/mode
    if not p.is_dir():return
    for r in read(p/'rank_online.csv'):
     if r['policy']=='known':continue
     k=(int(r['queries']),d,int(r['cap_bytes'])//1024,i*4+int(r['repeat']))
     data[k,mode,r['policy']]=r
    for r in read(p/'rank_switches.csv'):
     assert r['rejected']=='0'
     if r['requested'].startswith('rbs'):
      events[(d,int(r['cap_bytes'])//1024,mode)]=int(r['after'])
 print(db,'RBS median after',*[st.median(x for (d,b,m),x in events.items()if m==mode)for mode in ('v3','half')])
 answer={}
 for h in sorted({k[0]for k,m,p in data}):
  g=sorted({k for k,m,p in data if k[0]==h})
  assert len(g)==160
  for k in g:
   meta=[data[k,m,p]for p in ('online','rbs')for m in ('v3','half')]
   assert meta[0]['run_order']==meta[1]['run_order'] and meta[2]['run_order']==meta[3]['run_order']
   for attr in ('eval_seed','checksum','statements','batch_size'):assert len({r[attr]for r in meta})==1
  def val(a,mode='v3',p='online',field='total_ns'):
   return sum(int(data[k,mode,p][field]) for k in a)/1e6
  def compare(a):
   old=val(a);new=val(a,'half');ro=val(a,'v3','rbs');rn=val(a,'half','rbs')
   return [gain(new,old), gain(old,ro),gain(new,rn),gain(rn,ro),gain(new/rn,old/ro)]
  change=[gain(val([k],'half'),val([k])) for k in g]
  runs=[compare([k for k in g if k[3]==i])[0]for i in range(8)]
  case=[compare([k for k in g if k[1]==d])[0]for d in ds]
  b=lambda v:round(v,2)
  a=list(map(b,compare(g)))
  print(h,'change,old/RBS,new/RBS,RBS shift,norm',a,'median',b(st.median(change)),'wins',sum(v>0 for v in change),'runs',list(map(b,runs)),'by dataset',list(map(b,case)))
  answer[h]={'relative':a,'median':b(st.median(change)),'wins':sum(v>0 for v in change),'runs':list(map(b,runs)),'datasets':list(map(b,case)),'mean_totals':[b(val(g,m,p)/8)for m in ('v3','half')for p in ('online','rbs')]}
 return answer
if __name__=='__main__':
 for d in ('sqlite','duckdb','postgres'):
  r=analyze(d)
  if r:(base/d/'compare.json').write_text(json.dumps(r,indent=2))
