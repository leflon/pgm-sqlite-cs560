"""Summarize the long table-size study from the original CSVs after validation."""
from pathlib import Path
from collections import Counter
import argparse
import csv
import json
import sys
here=Path(__file__).resolve().parent
project=here.parents[1]
sys.path.insert(0, str(project/'scripts'))
from summarize_size_study import validate, breakdown, DB, NAMES, CAPS, POLICIES
from summarize_online_study import load
from run_metadata_study import file_hash

ap=argparse.ArgumentParser(description=__doc__)
ap.add_argument('--check-progress',action='store_true',help='verify completed jobs only')
args=ap.parse_args()
SIZES=(100_000,1_000_000,4_000_000)
settings=len(SIZES)*len(NAMES)*len(CAPS)
pairs=settings*len(DB)*2
arms=('binary','sparse','rbs','pgm')
horizons=[1024,10240,50176,100352,200192,400384,1000448,2000384,4000256,8000000,12000256,16000000]
reference=project/'results'/'size-study'/'eval'
root=here/'eval'
prefix=Counter()
def compare(n,e,folder,rows,manifest):
    old=reference/str(n)/e
    m=json.loads((old/'run.json').read_text(encoding='utf-8'))
    assert manifest['horizons']==horizons and m['horizons']==horizons[:6]
    for field in ('seed','repeats','batch_size','rows','engine','inputs','model_sha256','reference_sha256'):
        assert m[field]==manifest[field], (field,folder)
    prefix['build_changes']+=int(m['exe_sha256']!=manifest['exe_sha256'])
    for d in NAMES:
        with (old/d/'rank_online.csv').open('r',encoding='utf-8-sig',newline='') as f:
            for o in csv.DictReader(f):
                key=(d,int(o['cap_bytes']),int(o['queries']),int(o['repeat']))
                updated=rows[key][o['policy']]
                prefix['pairs']+=1
                for col in ('eval_seed','batch_size','statements','checksum','chosen','index_bytes','switches','rejects'):
                    assert o[col]==updated[col], (folder,key,col,o[col],updated[col])
                prefix['order_diffs']+=int(o['run_order']!=updated['run_order'])
if args.check_progress:
    for n in SIZES:
        sig=None
        for e in DB:
            folder=root/str(n)/e
            if not folder.is_dir():continue
            m,rows,a=load(folder)
            _,_,b=load(folder,'reference')
            compare(n,e,folder,rows,m)
            if sig is None:sig=(a,b)
            assert sig==(a,b)
            print(n,e,len(rows),'ok')
    print(dict(prefix))
    raise SystemExit
m,runs=validate(root,SIZES)
assert m['horizons']==horizons
assert m['repeats']==2 and m['batch_size']==512 and m['seed']==97700
assert set(m['datasets'])==set(NAMES)
for d in NAMES:
    assert m['inputs'][d]==file_hash(Path(m['datasets'][d]))
for (n,e), rows in runs.items():
    folder=root/str(n)/e
    compare(n,e,folder,rows,json.loads((folder/'run.json').read_text(encoding='utf8')))
assert prefix['pairs']==pairs*6*len(POLICIES)
def select(h,sizes=SIZES,engines=DB,reps=(0,1),datasets=NAMES,caps=CAPS):
    return [runs[n,e][d,c,h,i] for n in sizes for e in engines for d in datasets for c in caps for i in reps]
def total(cells,policy='online',metric='total_ns'):
    return sum(int(r[policy][metric]) for r in cells)
def pct(cells,base='rbs'):
    return 100*(1-total(cells)/total(cells,base))
def gain(cells,base='rbs'):
    return '{:+.2f}%'.format(pct(cells,base))
def arm(r):
    return r['online']['chosen'].rstrip('0123456789')
def choices(h,sizes=SIZES):
    result=Counter(arm(r) for r in select(h,sizes,('sqlite',),(0,)))
    assert set(result)<=set(arms) and sum(result.values())==len(sizes)*20
    return [str(result[x]) for x in arms]
def wins(cells):
    count=sum(int(r['online']['total_ns'])<int(r['rbs']['total_ns']) for r in cells)
    return f'{count}/{len(cells)}'
sizefmt={100000:'100K',1000000:'1M',4000000:'4M'}
groups=[(sizefmt[n],(n,)) for n in SIZES]+[('전체',SIZES)]
out=[]
def add(*lines):
    out.extend(lines)
def row(*values):
    add('| '+' | '.join(map(str,values))+' |')
def title(label,*cols):
    row(label,*cols)
    add('|:---|'+'---:|'*len(cols))
add('# 10만·100만·400만 행에서 1,600만 회까지의 온라인 인덱스 선택','',
    'SQLite, DuckDB, PostgreSQL에서 Facebook, Wikipedia, Books, OSM CellIDs의 정렬된 표본을 사용했다. 실제 존재하는 키를 행 번호 기준으로 균등 복원 추출했다. 인덱스 상한은 4, 8, 16, 32, 64 KiB였다. SQL 한 번에 키 512개씩, 세션당 총 31,250번 실행했다. 온라인 방식은 Binary로 시작하며 남은 조회 수를 모른다. 고정 RBS는 같은 메모리 한도에서 처음부터 사용했다.','',
    '**양수는 온라인 방식이 빠르다.** 절감률은 같은 측정점에서 100 × (1 − 온라인 시간 합 / 기준 시간 합)으로 계산했다. 결정, 구축, 전환, 실패한 구축과 SQL 실행을 포함하고 입력 준비와 모델 로딩은 제외했다. 각 열은 세션 시작부터 해당 조회 수까지의 누적값이다.','',
    '## 1. 고정 RBS 대비 시간 절감률','')
for chunk in (horizons[:6],horizons[6:]):
    title('테이블 행 수',*(f'{h:,}회' for h in chunk))
    for label,ns in groups:
        row(label,*(gain(select(h,ns)) for h in chunk))
    add('')
add('## 2. DB별 시간 절감률과 사용 중인 전략','',
    f'각 DB에서 세 크기를 합산했다. 맨 오른쪽 네 열은 크기 3개 × 데이터셋 4개 × 메모리 한도 5개로 구성한 {settings}개 조건 중 해당 전략을 사용 중인 조건 수다. 전략 경로가 세 DB와 두 반복에서 일치해 한 번씩만 셌다.','')
title('누적 조회 수',*DB.values(),'전체','Binary','Sparse','RBS','PGM')
for h in horizons:
    row(f'{h:,}', *(gain(select(h,engines=(e,))) for e in DB),gain(select(h)),*choices(h))
add('','## 3. 16M 조회에서 두 번의 반복 비교','',
    '회차별로 조회 seed와 정책 실행 순서를 바꿨다. 승수는 동일한 DB, 행 수, 데이터셋, 상한, seed에서 온라인의 총시간이 고정 RBS보다 짧았던 횟수다. 시간은 조건당 평균이다.','')
title('테이블 행 수','온라인 (ms)','고정 RBS (ms)','1회차','2회차','합산','온라인 승수')
end=horizons[-1]
for label,ns in groups:
    xs=select(end,ns)
    row(label,*(f'{total(xs,p)/len(xs)/1e6:,.2f}' for p in ('online','rbs')),
        *(gain(select(end,ns,reps=(rep,))) for rep in (0,1)),gain(xs),wins(xs))
add('','### 16M 조회에서 DB별 고정 RBS 대비 절감률','')
title('테이블 행 수',*DB.values(),'전체','Binary','Sparse','RBS','PGM')
for label,ns in groups:
    row(label,*(gain(select(end,ns,(e,))) for e in DB),gain(select(end,ns)),*choices(end,ns))
add('','## 4. 비용 모델을 크기별로 선택한 효과','',
    '여기서는 두 방식 모두 같은 온라인 전환 규칙을 썼다. 비교군은 100만 행에서 학습한 비용표를 행 수에 맞춰 조정한다. 크기별 모델은 각 크기에서 학습한 비용표를 사용한다. 100만 행에서는 두 방식이 같은 모델로 같은 전략을 선택하므로 시간 차이는 실행 편차다.','')
cmp_h=[1024,100352,400384,1000448,4000256,8000000,end]
title('테이블 행 수',*(f'{h:,}회' for h in cmp_h))
for label,ns in groups:
    row(label,*(gain(select(h,ns),'reference') for h in cmp_h))
add('','## 5. 400K 이후의 전략 전환','',
    f'400,384회부터 16,000,000회까지 실제로 전략을 바꾼 조건을 구분했다. 절감률은 각 그룹의 누적 시간으로 계산했다. 전체 기여도는 해당 그룹에서 아낀 시간을 {settings}개 조건 전체의 고정 RBS 시간으로 나눈 값이다. 그룹은 실행 후 분류했으므로 전환 자체의 인과 효과는 알 수 없다.','')
def transitions(ns):
    bucket={'RBS 유지':[], '기타 전략 유지':[], '전략 변경':[]}
    for n in ns:
        for d in NAMES:
            for c in CAPS:
                a,b=[runs[n,'sqlite'][d,c,q,0] for q in (400384,end)]
                diff=int(b['online']['switches'])-int(a['online']['switches'])
                if not diff:
                    assert a['online']['chosen']==b['online']['chosen']
                group='전략 변경' if diff else ('RBS 유지' if arm(b)=='rbs' else '기타 전략 유지')
                bucket[group].append((n,d,c))
    return bucket
title('그룹','조건 수','400K 절감률','16M 절감률','16M 전체 기여도')
base=total(select(end),'rbs')
for label,keys in transitions(SIZES).items():
    if not keys:continue
    early,late=([runs[n,e][d,c,q,i] for n,d,c in keys for e in DB for i in (0,1)] for q in (400384,end))
    share=100*(total(late,'rbs')-total(late))/base
    row(label,len(keys),gain(early),gain(late),f'{share:+.2f}%p')
add('','### 400K 이후 전환한 조건별 누적 결과','',
    '전환 시점은 이전 전략으로 마지막 배치를 끝냈을 때까지 처리한 누적 키 수다. 절감률은 각 조건에서 세 DB와 두 반복의 시간을 합산해 고정 RBS와 비교했다.','')
title('행 수','데이터셋','상한','전환 직전 누적 조회','전략','400K 절감률','16M 절감률')
for n,d,c in transitions(SIZES)['전략 변경']:
    with (root/str(n)/'sqlite'/d/'rank_switches.csv').open('r',encoding='utf-8-sig',newline='') as f:
        events=[x for x in csv.DictReader(f) if x['repeat']=='0' and int(x['cap_bytes'])==c and int(x['after'])>=400384 and x['rejected']=='0']
    assert events
    for ev in events:
        src,dst=(ev[k].rstrip('0123456789').upper() for k in ('from_arm','requested'))
        row(sizefmt[n],NAMES[d],f'{c//1024} KiB',f"{int(ev['after']):,}",f'{src} → {dst}',
            *(gain(select(h,(n,),datasets=(d,),caps=(c,))) for h in (400384,end)))
add('','### 테이블 크기별로 16M에서 시간을 줄인 조건','',
    '같은 크기에서 마지막 전략이 같은 조건끼리 묶었다. 누적 시간에는 이전 전략으로 처리한 조회도 포함된다. 기여도를 행 수별로 합하면 해당 크기의 전체 절감률이 된다.','')
title('행 수','마지막 전략','해당 데이터셋','조건 수','그룹 절감률','해당 크기 절감률에 기여')
for n in SIZES:
    group_total=total(select(end,(n,)),'rbs')
    for method,label in zip(arms,('Binary','Sparse','RBS','PGM')):
        keys=[(d,c) for d in NAMES for c in CAPS if arm(runs[n,'sqlite'][d,c,end,0])==method]
        if not keys:continue
        data=[runs[n,e][d,c,end,i] for d,c in keys for e in DB for i in range(2)]
        names=[NAMES[d] for d in NAMES if any(ds==d for ds,c in keys)]
        share=100*(total(data,'rbs')-total(data))/group_total
        row(sizefmt[n],label,'네 데이터셋 모두' if len(names)==len(NAMES) else ', '.join(names),
            len(keys),gain(data),f'{share:+.2f}%p')
add('','## 측정과 검증','',
    '- 한 세션을 16,000,000회까지 실행하면서 12개 누적 시점에서 시간을 기록했다. 측정점 사이의 시간을 중복 합산하지 않았다.',
    f'- 각 시점에서 {settings}개 조건 × 3개 DB × 2회 반복으로 총 {pairs}쌍을 비교했다. 같은 조회 스트림으로 정책을 짝지어 비교했다. seed는 97701과 97703이었다. 두 번의 측정만으로 작은 차이를 확정하기는 어렵다.',
    '- 이번에는 실행 시간을 줄이기 위해 비용표가 있는 세 가지 행 수만 측정했다. 학습에는 합성 데이터를, 평가에는 SOSD 데이터를 사용했다. 비용표 사이의 중간 크기로 일반화되는지는 이번 실험에서 평가하지 않았다.',
    '- 기존 400,384회까지의 여섯 시점에서 입력, 모델, 조회 결과 checksum, 전략, 인덱스 크기, 전환 및 거절 횟수를 대조했다. 장기 실험의 모든 수치는 이번 실행에서 다시 측정했다.',
    '- 기존 400K 실험과 실행 파일의 해시가 다르다. 16M까지 늘리면서 최종 조회 수를 아는 사전 선택 정책이 일부 조건에서 추가 탐색 방식을 사용해 실행 순서도 일부 달라졌다. 이번 세 크기의 비교에서는 각 DB에서 같은 실행 파일을 사용하고 두 번째 반복에서 실행 순서를 뒤집었다.',
    '- [상세 표](RESULTS.ko.md) · [실행 기록](progress.log) · [원본 측정](eval/) · [실행 스크립트](reproduce.py) · [요약 스크립트](summarize.py)','')
assert len(select(end))==pairs
assert all(r['online']['chosen']==r['reference']['chosen'] for h in horizons for r in select(h,(1_000_000,)))
details=['# 행 수와 누적 조회 수별 상세 측정','',
         '세 DB에서 10만·100만·400만 행을 각각 평가했다. 양수는 기준 대비 시간 절감을 뜻한다. 전체 절감률은 같은 시점의 실행 시간을 합산해 100 × (1 − 실험군 / 기준)으로 계산했다. [실험 조건과 요약](README.ko.md)','',
         *breakdown(m,runs,SIZES)]
(here/'RESULTS.ko.md').write_text('\n'.join(details)+'\n',encoding='utf-8')
doc='\n'.join(out)
(here/'README.ko.md').write_text(doc,encoding='utf-8')
print('OK',len(runs),'jobs',len(select(end))*len(POLICIES)*len(horizons),'rows',dict(prefix))
for label,ns in groups:
    print(label, *(gain(select(h,ns)) for h in horizons))
print('Endpoint per engine', {e:gain(select(end,engines=(e,))) for e in DB},choices(end))
