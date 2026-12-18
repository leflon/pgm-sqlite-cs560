"""Independently reconcile per-horizon exports with the 6 paired measurements."""
import csv, json, math, hashlib
from statistics import mean
from collections import Counter
from pathlib import Path
R=Path(__file__).resolve().parent
root=R.parents[1]
def read(path):
    with path.open(encoding="utf-8-sig") as f: return list(csv.DictReader(f))
def eq(a,b):
    assert math.isclose(float(a),float(b),rel_tol=1e-9,abs_tol=1e-7),(a,b)
def ratio(a,b):
    return 100*(a/b-1)
def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()
D=['facebook','wikipedia','books','osm_cellids']
fine=read(R/'by_dataset.csv')
agg=read(R/'by_horizon.csv')
checked=0
for phase in ('serial','parallel','paired'):
    engines=['sqlite','postgres']+(['duckdb'] if phase=='parallel' else [])
    table=R/phase/'tables'/'cells.csv'
    tests={}
    if table.exists():
        for r in read(table):
            if r['policy']=='rank_fast':
                tests[r['engine'],r['dataset'],r['budget'],r['queries']]=r
        assert len(tests)==len(engines)*264
    for e in engines:
        p=R/phase/e
        if not p.exists():continue
        m=json.loads((p/'run.json').read_text())
        old=root/'results'/'rank-holdout'/('serial-clean' if phase=='serial' else 'parallel')/e
        old_manifest=json.loads((old/'run.json').read_text())
        for k in ('exe_sha256','module_sha256','sample_sha256','model_sha256','rank_fit','jobs','seed','repeats'):
            if phase=='paired' and k=='seed': assert m[k]==93200
            else: assert m.get(k)==old_manifest.get(k),k
        for k in ('basic.tsv','rank.tsv'):
            assert digest(p/k)==digest(root/'results'/'rank-v3'/'filtered'/k)
        case={}
        for d in D:
            prior=old
            if d in D[:2]:prior=root/'results'/'rank-v3'/('serial' if phase=='serial' else '')/e
            if phase=='paired':prior=R/'serial'/e
            hist=[{(r['queries'],r['arm']):r for r in read(prior/d/str(i)/'candidates.csv')} for i in range(6)]
            raw=[{(r['queries'],r['arm']):r for r in read(p/d/str(i)/'candidates.csv')} for i in range(6)]
            record=[{(r['queries'],r['cap_bytes']):r for r in read(p/d/str(i)/'rank.csv') if r['policy']=='rank'} for i in range(6)]
            for past,now in zip(hist,raw):
                assert len(now)==88 and len(past)==(88 if phase=="paired" else 40)
                for k,pr in past.items():
                    assert all(pr[att]==now[k][att] for att in ('eval_seed','checksum','index_bytes','run_order')), (e,d,k)
            for x in fine:
                if (x['execution'],x['engine'],x['dataset'])!=(phase,e,d):continue
                h,b,cap=x['h'],x['budget'],x['cap']
                sparse='sparse'+x['sparse_stride']
                chosen=x['chosen']
                prefix=dict(binary='binary',sparse=sparse,pgm64='pgm64')
                names={k:a for k,a in prefix.items() if int(raw[0][h,a]['index_bytes'])<=int(cap)}
                costs={n:[] for n in names}
                model=[];retry=[];first=[];skip=[]
                for i in range(6):
                    values={k:int(raw[i][h,arm]['setup_ns'])+int(raw[i][h,arm]['read_ns']) for k,arm in names.items()}
                    for k in names: costs[k].append(values[k])
                    rec=record[i][h,cap]
                    request=rec['requested']
                    assert request==x['requested']
                    bad=request=='pgm64' and 'pgm64' not in values
                    assert int(bad)==int(x['fallback'])
                    assert prefix[chosen]==('binary' if bad else request)
                    fee=int(rec['decision_ns'])
                    setup=int(raw[i][h,'pgm64']['setup_ns'])
                    model.append(values[chosen]+fee+int(bad)*setup)
                    alt=values['sparse' if float(rec['sparse_delta_ns'])<0 else 'binary'] if bad else values[chosen]
                    retry.append(alt+fee+int(bad)*setup)
                    skip.append(alt+fee)
                    first.append(values.get('pgm64',values['sparse']+setup))
                eq(mean(model)/1e6,x['est_ms'])
                eq(mean(first)/1e6,x['pgm_first_ms'])
                eq(mean(skip)/1e6,x['prescreen_ms'])
                eq(mean(retry)/1e6,x['rerouted_ms'])
                eq(ratio(mean(model),min(map(mean,costs.values()))),x['regret_pct'])
                if tests:
                    ref=tests[e,d,b,h]
                    eq(ref['estimator_ms'],x['est_ms'])
                    assert x['oracle']==ref['oracle'] and x['chosen']==ref['chosen']
                case[d,b,h]=costs,model,retry,first,skip
        assert len(case)==264
        for t in agg:
            if (t['execution'],t['engine'])!=(phase,e):continue
            keys={'all':D,'original':D[:2],'holdout':D[2:]}[t['group']]
            z=[case[d,t['budget'],t['h']] for d in keys]
            shared=set.intersection(*(set(v[0]) for v in z))
            fixed={k:[sum(v[0][k][i] for v in z) for i in range(6)] for k in shared}
            f=min(fixed.values(),key=mean)
            model,retry,first,skip=([sum(v[j][i] for v in z) for i in range(6)] for j in (1,2,3,4))
            eq(mean(f)/1e6,t['fixed_ms'])
            eq(mean(model)/1e6,t['estimator_ms'])
            eq(ratio(mean(model),mean(f)),t['vs_fixed_pct'])
            eq(sum(x<y for x,y in zip(model,f)),t['wins_fixed'])
            eq(ratio(mean(model),mean(first)),t['vs_pgm_first_pct'])
            eq(ratio(mean(retry),mean(f)),t['reroute_vs_fixed_pct'])
            eq(ratio(mean(skip),mean(f)),t['perfect_screen_vs_fixed_pct'])
        checked+=len(case)
        print(phase,e,"all original prefixes match, 264 cases and 198 aggregates verified")
assert len(fine)==checked and len(agg)==checked*3//4
