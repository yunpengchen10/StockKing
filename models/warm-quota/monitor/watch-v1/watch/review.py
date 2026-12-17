"""Five-minute local confirmation. The program only reads Stock King publications.
No account operations, no browser and no automatic opening of links.
"""
from __future__ import annotations
import os, json, sqlite3, re, hashlib, math
from datetime import datetime, timedelta
from pathlib import Path
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from statistics import median
from collections import Counter
from .feeds import fetch_quotes, fetch_detail, SH
from notify.local_notice import send_notice

APP=Path(os.environ['APPDATA'])/'Stock King'
HOME=APP/'data/daily/king-adaptive'
REPORTS=Path(os.environ['LOCALAPPDATA'])/'Stock King/TimingWatch'
MAIN=re.compile(r'(?:000|001|002|003|600|601|603|605)[0-9]{3}')
def clock():return datetime.now(SH)
def stamp(value):
    try:
        t=datetime.fromisoformat(value)
        if t.tzinfo:return t.astimezone(SH)
    except (ValueError,TypeError):pass
    return None

def session(t):
    if not t or t.weekday()>4:return None
    hm=t.hour*100+t.minute
    return 'am' if 930<=hm<1130 else 'pm' if 1300<=hm<1457 else None

def fresh(ts, now, age=30):
    t=stamp(ts)
    return bool(t and session(now) and session(t)==session(now) and now.date()==t.date() and
                0<=(now-t).total_seconds()<=age)

def read_db(path):
    db=sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=2)
    db.execute('PRAGMA query_only=ON')
    return db

def roster(now, nominations=None):
    day=now.date().isoformat()
    docs=[]
    if nominations is None:
        with closing(read_db(HOME/'published-picks-v1.sqlite3')) as db:
            docs=[json.loads(v) for v, in db.execute('select document from publications where as_of>=? and as_of<? order by as_of desc',(day,day+'Z'))]
    eligible={}
    for d in docs:
        pub=stamp(d.get('publishedAt'))
        if not pub or pub>now or pub.date()!=now.date() or d.get('status')!='published' or d.get('strategyId')!='all':continue
        auction=d.get('scanSlot')=='0925' and d.get('official') and d.get('version','').startswith('opening-auction-')
        if not auction and d.get('version') not in ('strategy-channels-v6','strategy-channels-v7','strategy-channels-v8'):continue
        for band in ('items','heatWatch'):
            for row in d.get(band) or []:
                code=row.get('code','')
                src=stamp(row.get('sourceTime'))
                if not MAIN.fullmatch(code) or not src or src.date()!=now.date() or src>pub or 'ST' in row.get('name','').upper():continue
                rec=eligible.setdefault(code,dict(origin=d['runId'],wasPick=False))
                if band=='items':rec['wasPick']=True
                if auction:rec['auctionPrice']=row['price']
    from index_switch.index_snapshot import current, shortlist
    from index_switch.decisions import candidate_rows
    snapshot=current(now) if nominations is None else None
    selected = candidate_rows(snapshot, shortlist(snapshot)) if nominations is None else nominations
    for code, nomination in selected.items():
        if MAIN.fullmatch(code):
            eligible.setdefault(code, nomination).update(dailyRank=nomination['dailyRank'],
                                                        dailyClose=nomination['dailyClose'])
    if not eligible:return {},{},set()
    # A stale snapshot supplies identifiers only. All prices and flows are re-fetched.
    with closing(read_db(HOME/'market-emotion/market-emotion.sqlite3')) as db:
        hist=db.execute('select payload from observations where received_at<=? and trading_day>=? order by received_at desc limit 1',
            (now.isoformat(),(now.date()-timedelta(days=10)).isoformat())).fetchone()
    if not hist:return {},{},set()
    universe={c for c in json.loads(hist[0])['rows'] if MAIN.fullmatch(c)}
    packet=json.loads((HOME/'sector-membership/xuangu-industries-v1.json').read_bytes())
    fetched=stamp(packet.get('fetchedAt'))
    if not fetched or not 0<=(now-fetched).total_seconds()<8*86400:return {},{},set()
    sectors={x['code']:x['industry'] for x in packet['value']['rows'] if x.get('industry') and x.get('sourceDate') and x['sourceDate']<=day and x['code'] in universe}
    return {k:r for k,r in eligible.items() if k in sectors},sectors,universe

def sample(codes,n):
    return sorted(codes,key=lambda c:hashlib.sha256(('stock-king-7/'+c).encode()).digest())[:n]

def groups(eligible,sectors,universe):
    market=sample(universe,300)
    pools={ind:sample([c for c in universe if sectors.get(c)==ind],25) for ind in {sectors[c] for c in eligible}}
    return market,pools

def valid(q,now):
    return bool(q and fresh(q['source_time'],now) and MAIN.fullmatch(q['code'])
                and not any(v in q['name'].upper() for v in ('ST','退','N股'))
                and not q['name'].upper().startswith(('N','C')) and q['pre_close']>0 and q['volume']>0)

def safe(q,now):
    if not valid(q,now):return False
    p=q['price'];vw=q['amount']/q['volume']
    return (q['limit_down']<q['low']<=p<=q['high']<q['limit_up'] and q['low']<=q['open_price']<=q['high']
            and q['low']-.01<=vw<=q['high']+.01 and 0<q['bid1']<q['ask1']<q['limit_up'] and q['ask_size']>0
            and p>q['open_price'] and p>q['pre_close'] and q['high']>q['low'] and p-vw<q['limit_up']-p
            and (q['ask1']/q['bid1']-1)<=.005)

def breadth(codes,quotes,prior,minimum):
    observed=[quotes[c] for c in codes if c in quotes]
    if len(observed)<max(minimum,math.ceil(.8*len(codes))):return None
    moves=[q['price']/q['pre_close']-1 for q in observed]
    recent=[q['price']/prior[q['code']]-1 for q in observed if prior.get(q['code'],0)>0]
    pct=lambda a:100*sum(v>0 for v in a)/len(a)
    return dict(n=len(observed),up=pct(moves),median=median(moves)*100,
        up5=pct(recent) if len(recent)>=max(minimum,math.ceil(.8*len(codes))) else None,
        median5=median(recent)*100 if len(recent)>=max(minimum,math.ceil(.8*len(codes))) else None)

def peer_ok(m,s):
    if not m or not s:return False
    day=s['up']>=50 and s['median']>0
    advancing=s['up5'] is not None and s['up5']>=50 and s['median5']>0
    if s['up5'] is not None and s['up5']<100/3:return False
    return day or advancing

def weak(m):
    return m['up']<100/3 or (m['up5'] is not None and m['up5']<100/3)

def ready(q,d,market,sector,now):
    if not safe(q,now) or not peer_ok(market,sector):return None
    if not fresh(d.get('bar_time'),now,119) or d.get('flow_time')!=d['bar_time']:return None
    seq=d.get('prices') or []
    if len(seq)<6 or any(not math.isfinite(v) or not q['low']-.01<=v<=q['high']+.01 for v in seq[-6:]):return None
    end=stamp(d['bar_time'])
    since=end.replace(hour=9 if end.hour<12 else 13,minute=30 if end.hour<12 else 0,second=0,microsecond=0)
    three,five,longer=[d.get('flow'+k) for k in ('3','5','15')]
    if (end-since).total_seconds()<360:return None
    if any(x is None or not math.isfinite(x) or x<=0 or x>q['amount'] for x in (three,five)):return None
    if longer is None and (end-since).total_seconds()>=960:return None
    if longer is not None and (not math.isfinite(longer) or longer<=0 or longer>q['amount']):return None
    a=seq[-6:]
    # Require a pullback, a held low and an actual recovery rather than chasing the first spike.
    if not (max(a[:3])>min(a[3:5])>=min(a[:3]) and a[-1]>a[-2] and a[-1]>=a[-3] and q['price']>=a[-1]):return None
    limit=min(.001 if weak(market) else .003, (q['limit_up']/q['price']-1)/10)
    if q['price']>a[-1]*(1+limit)+1e-8:return None
    if weak(market) and (sector['up5'] is None or sector['up5']<50 or sector['median5']<=0):return None
    return dict(last=a[-1],cap=limit,weak=weak(market),peer=sector,flow3=three,flow5=five,flow15=longer,
                through=d['bar_time'],path=a)

def can_publish(old,new,facts,now):
    if not safe(new,now) or any(new[k]!=old[k] for k in ('code','pre_close','open_price','limit_up','limit_down')):return False
    return (stamp(new['source_time'])>=stamp(old['source_time']) and fresh(facts['through'],now,119)
            and facts['last']<=new['price']<=min(old['price'],facts['last'])*(1+facts['cap'])+1e-8)

def chunks(codes, *, deadline=None):
    everything=sorted(set(codes))
    parts=[everything[i:i+120] for i in range(0,len(everything),120)]
    def pull(batch):
        if deadline is not None and clock()>=deadline:return {}
        return fetch_quotes(batch)
    with ThreadPoolExecutor(2) as pool:
        results=list(pool.map(pull,parts))
        missing=[part for part,result in zip(parts,results) if not result]
        if missing and len(missing)<len(parts):
            results.extend(pool.map(pull,missing))
        return {k:v for batch in results for k,v in batch.items()}

def evaluate(eligible,sectors,universe,prior,seen,*,held=(),trial=False):
    market,pools=groups(eligible,sectors,universe)
    quotes=chunks(market+list(eligible)+[c for group in pools.values() for c in group])
    now=clock()
    quotes={c:q for c,q in quotes.items() if valid(q,now)}
    m=breadth(market,quotes,prior,200)
    meta=dict(sourceTime=now.isoformat(),market=m,universe=len(universe),candidates=len(eligible),fresh=len(quotes))
    snapshot={c:q['price'] for c,q in quotes.items()}
    if not m:return [],dict(meta,status='insufficient_market'),snapshot
    pool={}
    for c in eligible:
        if c in seen or not safe(quotes.get(c),now):continue
        if 'dailyClose' in eligible[c] and (
                abs(quotes[c]['pre_close']-eligible[c]['dailyClose'])>.005
                or quotes[c]['name'].upper().startswith(('XD','XR','DR'))):
            continue
        s=breadth([x for x in pools[sectors[c]] if x!=c],quotes,prior,3)
        if peer_ok(m,s):pool[c]=s
    # Cap detailed provider requests. Prefer current liquidity and peer support among near-VWAP stocks.
    rank=lambda c:(eligible[c].get('dailyRank',99),not eligible[c]['wasPick'],-pool[c]['up'],abs(quotes[c]['price']*quotes[c]['volume']/quotes[c]['amount']-1),-quotes[c]['amount'],c)
    candidates=sorted(pool,key=rank)[:15]
    passed={}
    with ThreadPoolExecutor(4) as tp:
        for c,d in zip(candidates,tp.map(lambda c:fetch_detail(c,now),candidates)):
            f=ready(quotes[c],d,m,pool[c],clock())
            if f:passed[c]=f
    recheck=list(dict.fromkeys([*passed,*held]))
    latest=(fetch_quotes(recheck,include_held=True) if held else fetch_quotes(recheck)) if recheck else {}
    end=clock()
    if trial:
        meta['marks']={c:latest[c]['price'] for c in held if latest.get(c)
                       and latest[c]['code']==c and fresh(latest[c]['source_time'],end,20)}
        meta['markTimes']=[latest[c]['source_time'] for c in meta['marks']]
    picks=[];used=set()
    for code,facts in passed.items():
        q=latest.get(code)
        if (not trial and sectors[code] in used) or not can_publish(quotes[code],q,facts,end):continue
        if (end-now).total_seconds()>30:continue
        used.add(sectors[code])
        picks.append(dict(code=code,name=q['name'],price=q['price'],source=q['source'],sourceTime=q['source_time'],
            bid=q['bid1'],ask=q['ask1'],askShares=q['ask_size'],industry=sectors[code],timing=facts,
            origin=eligible[code]['origin'],auctionPrice=eligible[code].get('auctionPrice'),rank=len(picks)+1))
        if not trial and len(picks)>=3:break
    meta.update(status='reviewed',details=len(candidates),peerCandidates=len(pool),qualified=len(passed))
    return picks,meta,snapshot
