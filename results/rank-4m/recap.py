"""Break out the budget sweep by horizon without adding overlapping cumulative times."""
import csv
import json
import math
import sys
from collections import Counter
from pathlib import Path
from statistics import mean, median

BASE = Path(__file__).resolve().parent
REPO = BASE.parents[1]
sys.path.insert(0, str(REPO/"scripts"))
from summarize_rank_study import analyze
from summarize_budget_study import BUDGETS
from run_metadata_study import file_hash

DATA = ("facebook", "wikipedia", "books", "osm_cellids")
MODES = {"paired": ("sqlite", "postgres"), "serial": ("sqlite", "postgres"), "parallel": ("sqlite", "postgres", "duckdb")}
FLATS = ("binary", "sparse", "pgm64")
H = (1000,10000,100000,400000,1000000,1500000,2000000,2500000,3000000,3500000,4000000)
MAIN = "rank_fast"
REPS = 6
def read(p):
    with p.open(encoding="utf-8-sig",newline="") as f:
        return list(csv.DictReader(f))

def save(p, rows):
    assert rows
    with p.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

def pct(a,b):
    return 100*(a/b - 1)

def engine_results(mode,engine):
    path=BASE/mode/engine
    meta=json.loads((path/"run.json").read_text())
    assert meta["rows"]==10**6 and meta["engine"]==engine and meta["repeats"]==REPS
    assert tuple(meta["horizons"])==H and tuple(meta["datasets"])==DATA
    assert (meta["seed"],meta["jobs"])=={"serial":(93200,1),"parallel":(91700,12),"paired":(93200,12)}[mode]
    for d,sha in meta["sample_sha256"].items():
        assert file_hash(REPO/meta["datasets"][d])==sha
    assert meta["rank_fit"]==json.loads((REPO/"results/rank-v3/filtered/fit.json").read_text())
    rows,_,shared=analyze(path,REPO/"results/rank-v3/models")
    by={(r["dataset"],r["budget"],r["queries"],r["policy"]):r for r in rows}
    assert len(rows)==len(by)==5*len(DATA)*len(H)*len(BUDGETS)
    fine,grouped=[],[]
    trajectories={}
    for d in DATA:
        candidates={}
        record={}
        for rep in range(REPS):
            folder=path/d/str(rep)
            for v in read(folder/"candidates.csv"):
                candidates[int(v['queries']),v['arm'],rep]=v
            for v in read(folder/"rank.csv"):
                if v["policy"]=="rank":
                    record[int(v['queries']),int(v["cap_bytes"]),rep]=v
        for b in BUDGETS:
            for h in H:
                row=by[d,b,h,MAIN]
                cap=row["cap_bytes"]
                sparse="sparse"+str(row["sparse_stride"])
                arms={"binary":"binary","sparse":sparse}
                if row["pgm_eligible"]:
                    arms['pgm64']='pgm64'
                decisions=[record[h,cap,i] for i in range(REPS)]
                r=decisions[0]
                for v in decisions:
                    assert v["requested"]==row["requested"]
                times={name:[int(candidates[h,arm,i]["total_ns"])/1e6 for i in range(REPS)] for name,arm in arms.items()}
                all_pgm=[int(candidates[h,"pgm64",i]["total_ns"])/1e6 for i in range(REPS)]
                pgm_setup=[int(candidates[h,"pgm64",i]["setup_ns"])/1e6 for i in range(REPS)]
                sparse_setup=[int(candidates[h,sparse,i]["setup_ns"])/1e6 for i in range(REPS)]
                fees=[int(v["decision_ns"])/1e6 for v in decisions]
                nonpgm="sparse" if float(r["sparse_delta_ns"])<0 else "binary"
                actual=row["chosen"]
                extra=[s*row["fallback"] for s in pgm_setup]
                # Counterfactuals reuse each trial's exact chosen trajectory and fee.
                # Rerouting after a rejection still pays for the failed build.
                reroute=nonpgm if row["fallback"] else actual
                est=[x+f+w for x,f,w in zip(times[actual],fees,extra)]
                retry=[x+f+w for x,f,w in zip(times[reroute],fees,extra)]
                prescreen=[x+f for x,f in zip(times[reroute],fees)]
                assert math.isclose(mean(est),row['estimator_ms'])
                assert math.isclose(min(map(mean,times.values())),row['oracle_ms'])
                # A simple PGM-first policy always attempts construction. On overflow it
                # pays for the failed setup and uses the budget's sparse index.
                pgmfirst=times['pgm64'] if 'pgm64' in times else [u+v for u,v in zip(pgm_setup,times['sparse'])]
                trajectories[d,b,h]=times,est,retry,prescreen,pgmfirst
                peg=[x-y for x,y in zip(all_pgm,times["sparse"])]
                gap=mean(peg)
                setup=mean(pgm_setup)-mean(sparse_setup)
                delta=float(r["pgm_delta_ns"])/1e6
                sparse_delta=float(r["sparse_delta_ns"])/1e6
                assert math.isclose(delta-sparse_delta,row["predicted_pgm_minus_sparse_ms"],abs_tol=1e-8)
                fine.append(dict(execution=mode,engine=engine,dataset=d,h=h,budget=b,cap=cap,
                     pgm_bytes=row["pgm_bytes"],sparse_bytes=row["sparse_bytes"],estimated_bytes=float(r['size_estimate']),
                     sparse_stride=row['sparse_stride'],eligible=row["pgm_eligible"],requested=row["requested"],
                     chosen=actual,oracle=row["oracle"],fallback=row["fallback"],binary_ms=row['binary_ms'],
                     pgm_ms=row["pgm64_ms"],sparse_ms=row['sparse_ms'],est_ms=mean(est),selection_us=row['decision_us'],
                     wasted_ms=mean(extra),regret_pct=row['regret_pct'],pred_p_minus_b_ms=delta,pred_s_minus_b_ms=sparse_delta,
                     pred_p_minus_s_ms=delta-sparse_delta,measured_p_minus_s_ms=gap,setup_p_minus_s_ms=setup,
                     read_p_minus_s_ns=(gap-setup)*1e6/h,pgm_vs_sparse_pct=pct(mean(all_pgm),mean(times['sparse'])),
                     pgm_sparse_paired_median_pct=median(pct(x,y) for x,y in zip(all_pgm,times['sparse'])),
                     pgm_beats_sparse=sum(x<0 for x in peg),pgm_best_repeats=sum(p<min(s,u) for p,s,u in zip(all_pgm,times["sparse"],times["binary"])),
                     previous_ms=by[d,b,h,'previous']['estimator_ms'],basic_ms=by[d,b,h,'basic_fast']['estimator_ms'],
                     pgm_first_ms=mean(pgmfirst),retry_choice=reroute,rerouted_ms=mean(retry),prescreen_ms=mean(prescreen),
                     best_choice_repeats=sum(times[actual][i]==min(v[i] for v in times.values()) for i in range(REPS))))
    for ds_group,ds in (("all",DATA),("original",DATA[:2]),("holdout",DATA[2:])):
        for b in BUDGETS:
            for h in H:
                cells=[by[d,b,h,MAIN] for d in ds]
                tuples=[trajectories[d,b,h] for d in ds]
                def summed(arrays):return [sum(x) for x in zip(*arrays)]
                flat={k:summed(t[k] for t,*_ in tuples) for k in FLATS if all(k in t for t,*_ in tuples)}
                fix=min(flat,key=lambda k:mean(flat[k]))
                best=mean(flat[fix])
                est=summed(t[1] for t in tuples)
                retry=summed(t[2] for t in tuples)
                prescreen=summed(t[3] for t in tuples)
                pgmfirst=summed(t[4] for t in tuples)
                strong=min(mean(pgmfirst),best)
                oracle=sum(row["oracle_ms"] for row in cells)
                def total(policy):return sum(by[d,b,h,policy]['estimator_ms'] for d in ds)
                assert math.isclose(total(MAIN),mean(est))
                assert oracle<=min(mean(est),best)+1e-8
                grouped.append(dict(execution=mode,engine=engine,group=ds_group,h=h,budget=b,n=len(ds),
                        binary_ms=mean(flat["binary"]),sparse_ms=mean(flat["sparse"]),
                        pgm_ms=mean(flat['pgm64']) if "pgm64" in flat else "",best_fixed=fix,fixed_ms=best,
                        estimator_ms=mean(est),vs_fixed_pct=pct(mean(est),best),
                        vs_previous_pct=pct(mean(est),total('previous')),vs_basic_pct=pct(mean(est),total('basic_fast')),
                        wins_fixed=sum(x<y for x,y in zip(est,flat[fix])),
                        paired_median_pct=median(pct(x,y) for x,y in zip(est,flat[fix])),
                        oracle_ms=oracle,headroom_pct=-pct(oracle,best),regret_pct=pct(mean(est),oracle),
                        hit_count=sum(r["optimal_choice"] for r in cells),fallbacks=sum(r["fallback"] for r in cells),
                        reroute_vs_fixed_pct=pct(mean(retry),best),perfect_screen_vs_fixed_pct=pct(mean(prescreen),best),
                        pgm_first_ms=mean(pgmfirst),vs_pgm_first_pct=pct(mean(est),mean(pgmfirst)),
                        strong_ms=strong,vs_strong_pct=pct(mean(est),strong),
                        retry_wins=sum(x<y for x,y in zip(retry,est)),
                        retry_vs_est_pct=pct(mean(retry),mean(est))))
    return fine,grouped,shared

def main():
    fine=[]; summary=[]
    for mode,engines in MODES.items():
        ref=None
        for engine in engines:
            if not (BASE/mode/engine).exists():
                continue
            f,s,shared=engine_results(mode,engine)
            assert ref is None or ref==shared
            ref=shared
            print(mode,engine,len(f),len(s))
            fine.extend(f);summary.extend(s)
    save(BASE/'by_dataset.csv',fine)
    save(BASE/'by_horizon.csv',summary)

if __name__=="__main__":
    main()
