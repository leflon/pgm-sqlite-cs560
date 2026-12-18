from pathlib import Path
import csv
from collections import Counter
from statistics import median,mean
base=Path(__file__).resolve().parent
def load(path):
    with path.open(encoding='utf-8') as f: return list(csv.DictReader(f))
def save(name,records):
    with (base/name).open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=records[0])
        w.writeheader();w.writerows(records)
all_stats=[]
comparisons=[]
for count,filename in ((1000000,'measurements.csv'),(4000000,'measurements4m.csv')):
    raw=load(base/filename)
    assert len(raw)==200
    for name in ['facebook','wikipedia','books','osm_cellids']:
        dt=[r for r in raw if r['dataset']==name]
        arms=['binary','sparse','pgm64','sparse64k','stx']
        for i in range(10):
            g=[r for r in dt if int(r['rep'])==i]
            assert len({r['checksum'] for r in g})==1 and len({r['arm'] for r in g})==5 and all(int(r['queries'])==count and int(r['seed'])==93201+2*i for r in g)
        t={}; p={}; s={}; sizes={}
        for arm in arms:
            rows=sorted([r for r in dt if r['arm']==arm],key=lambda r:int(r['rep']))
            assert Counter(r['slot'] for r in rows)==Counter({str(i):2 for i in range(5)})
            assert len({r['bytes'] for r in rows})==1
            p[arm]=[int(r['seek_ns'])/count for r in rows]
            s[arm]=[int(r['build_ns'])/1e6 for r in rows]
            sizes[arm]=int(rows[0]['bytes'])
            t[arm]=[x*count/1e6+y for x,y in zip(p[arm],s[arm])]
            all_stats.append(dict(dataset=name,queries=count,method=arm,index_bytes=sizes[arm],segment_count=int(rows[0]['segments']),height=int(rows[0]['height']),mean_seek_ns=mean(p[arm]),median_seek_ns=median(p[arm]),mean_build_ms=mean(s[arm]),median_build_ms=median(s[arm]),mean_combined_ms=mean(t[arm]),median_combined_ms=median(t[arm])))
        assert sizes["sparse"]<=sizes["pgm64"]<=65536 and sizes["sparse64k"]<=65536
        for arm in arms:
            if arm=='pgm64':continue
            cmp=dict(dataset=name,queries=count,baseline=arm,pgm_bytes=sizes['pgm64'],baseline_bytes=sizes[arm])
            for label,z in [('seek_ns',p),('combined_ms',t)]:
                pg,other=z['pgm64'],z[arm]
                cmp['pgm_'+label]=median(pg)
                cmp['baseline_'+label]=median(other)
                cmp[label+'_pct']=100*(median(pg)/median(other)-1)
                cmp[label+'_paired_wins']=sum(x<y for x,y in zip(pg,other))
            comparisons.append(cmp)
            print(name,count,arm, *[round(v,3) for v in list(cmp.values())[5:]])
save('lookup_summary.csv',all_stats)
save('pgm_comparison.csv',comparisons)
