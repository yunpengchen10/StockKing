"""Five-minute 440-stock confirmation, using identical gates for stored observations.

No orders or ledger writes. Today's notifications consume notification slots only.
All observations have provider times. Never replace a missing detail with a bar
from a later review. Only final, independently rechecked ideas can be published.
"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,timedelta
from math import isfinite
import hashlib
import json
import sqlite3
import zlib

from . import review as r
from . import feeds
from index_switch import pilot, registered_plan as plan
from index_switch.registered import read_registered, same_version
from index_switch.registered_close import load
from index_switch import quota_snapshot as quota
from index_switch.registered_overlay import supplement
from index_switch.decisions import candidate_rows

VERSION = 'registered-440-v2'
SINA_BARS='https://quotes.sina.cn/cn/api/jsonp_v2.php/=/CN_MarketDataService.getKLineData'


def completed_bars(raw,now):
    """Only parse the JSON array from the regular Sina endpoint. No script execution."""
    _,start,rest=raw.partition(b'=(')
    if not start or not rest.rstrip().endswith(b');'):
        raise ValueError('invalid bar response')
    data=json.loads(rest.rstrip()[:-2])
    if not isinstance(data,list) or len(data)>24:
        raise ValueError('invalid bar list')
    rows={}
    minute=now.replace(second=0,microsecond=0)
    for row in data:
        at=datetime.strptime(row['day'],'%Y-%m-%d %H:%M:%S').replace(tzinfo=feeds.SH)
        if at.second or at.date()!=now.date() or r.session(at-feeds.MINUTE)!=r.session(now):
            continue
        # A current partial bar only marks the boundary of the preceding complete one.
        if at>minute+feeds.MINUTE or at in rows:raise ValueError('conflicting minutes')
        rows[at]=row
    if not rows:return [],None
    end=max(rows)-feeds.MINUTE
    if not 0<=(now-end).total_seconds()<120:return [],None
    prices=[]
    for i in range(5,-1,-1):
        row=rows.get(end-i*feeds.MINUTE)
        if not row:return [],None
        op,hi,lo,cl,vol,amount=(feeds._num(row[k]) for k in ('open','high','low','close','volume','amount'))
        if not (0<lo<=min(op,cl)<=max(op,cl)<=hi and vol>0 and vol.is_integer()
                and lo-.01<=amount/vol<=hi+.01):
            return [],None
        prices.append(cl)
    return prices,end


def detail(c,first):
    if not r.MAIN.fullmatch(c):return {}
    symbol=feeds._symbol(c)
    d={'prices':[],'source':'sina','flowSource':'tencent'}
    try:
        with feeds.requests.Session() as session:
            session.trust_env=False
            with session.get(SINA_BARS,params=dict(symbol=symbol,scale='1',ma='no',datalen=15),
                             headers={'User-Agent':'StockKingPublicQuotes/1.0','Referer':'https://finance.sina.com.cn/'},
                             allow_redirects=False,timeout=(2,3),stream=True) as resp:
                if resp.status_code!=200:return d
                raw=bytearray()
                for chunk in resp.iter_content(8192):
                    raw.extend(chunk)
                    if len(raw)>=65536:return d
        prices,end=completed_bars(raw,first)
        if not prices:return d
        d.update(prices=prices,bar_time=end.isoformat())
        flow=json.loads(feeds._request(feeds.FLOW_URL,{'code':symbol,'type':'todayFundTrend,todayFundFlow'}))
        values=feeds._flows(flow,symbol,end,first)
        if values:d.update(values,flow_time=end.isoformat())
    except (feeds._ERRORS+(AttributeError,)):
        pass
    return d


def initial(now, seen):
    return dict(strategy=VERSION, status='reviewed', sourceTime=now.isoformat(),
                close='', pool=440, candidates=0, checked=0, details=0,
                qualified=0, mode='待确认', cap=0, used=len(seen),
                heldCount=0, revision=None, budgetRevision=None,
                primary=[], shadow=[], market=None, rejections={}, reason='')


def mode(m, base):
    """Regime based on breadth, median moves, 5-minute pulse and downside tail.
    A one-step expansion from yesterday needs fresh intraday confirmation.
    A sudden reversal can tighten the cap immediately.
    """
    if not m:
        return '待确认',0
    cap=min(3,base)
    if (m['up']<=100/3 or m['median']<=-.5 or m['tail']>=10
            or (m['median5'] is not None and m['median5']<=-.5)
            or (m['up5'] is not None and m['up5']<100/3)):
        return '保守',1
    if m['up5'] is None or m['median5'] is None:
        limit=min(2,cap)
    elif (m['up']>=55 and m['median']>0 and m['up5']>=55 and m['median5']>0):
        limit=min(3,cap+1)
    elif m['up']>=50 and m['median']>0 and m['up5']>=50 and m['median5']>0:
        limit=2
    else:
        limit=min(2,cap)
    return ('保守','均衡','积极')[limit-1],limit


def initial_gap(q, close, now):
    if not q or not r.valid(q,now):
        return '缺少新鲜有效报价'
    if abs(q['pre_close']-close)>.005 or q['name'].upper().startswith(('XD','XR','DR')):
        return '昨收不符或除权除息'
    if q['price']<=q['open_price']:
        return '未高于开盘价'
    if q['price']<=q['pre_close']:
        return '未高于昨收'
    if not r.safe(q,now):
        return '价格区间、涨跌停或盘口未通过'
    return ''


def detail_gap(d, now):
    if not r.fresh(d.get('bar_time'),now,119) or len(d.get('prices') or [])<6:
        return '不足六个连续有效分钟'
    if d.get('flow_time')!=d.get('bar_time') or d.get('flow3') is None or d.get('flow5') is None:
        return '分钟与资金数据不完整'
    end=r.stamp(d['bar_time'])
    start=end.replace(hour=9 if end.hour<12 else 13,minute=30 if end.hour<12 else 0,second=0,microsecond=0)
    if (end-start).total_seconds()>=960 and d.get('flow15') is None:
        return '缺少十五分钟资金数据'
    if any(d.get('flow'+k) is not None and d['flow'+k]<=0 for k in ('3','5','15')):
        return '短时资金未持续流入'
    return '分时回踩、反弹或追价条件未满足'


def screen(obs):
    """Screen all ranked names. No portfolio constraint is applied at this stage."""
    t=r.stamp(obs['firstAt'])
    quotes={k:v for k,v in obs['quotes'].items() if r.valid(v,t)}
    prices={k:q['price'] for k,q in quotes.items()}
    m=r.breadth(obs['sample'],quotes,obs['prior'],200)
    peers,blocks={},{}
    if not m:
        return None,peers,blocks,prices
    m['tail']=100*sum(quotes[k]['price']<=.95*quotes[k]['pre_close']
                      for k in obs['sample'] if k in quotes)/m['n']
    for c in obs['order']:
        if c not in obs['industries']:
            blocks[c]='行业或市场样本缺失'
            continue
        reason=initial_gap(quotes.get(c),obs['close'][c],t)
        if reason:
            blocks[c]=reason
            continue
        group=obs['groups'][obs['industries'][c]]
        s=r.breadth([p for p in group if p!=c],quotes,obs['prior'],3)
        if not s:
            blocks[c]='同业有效样本不足'
        elif not r.peer_ok(m,s):
            blocks[c]='同业上涨面或短时走势不足'
        else:
            peers[c]=s
    return m,peers,blocks,prices


def intraday(obs,m,peers,blocks):
    passed={}
    when=r.stamp(obs['detailAt'])
    for c,s in peers.items():
        if c in obs.get('deferred',[]):
            blocks[c]='报价时效窗口不足，等待下一轮分时复核'
            continue
        d=obs['minutes'].get(c,{})
        f=r.ready(obs['quotes'][c],d,m,s,when)
        if f:
            passed[c]=f
        else:
            blocks[c]=('初次报价已过期' if not r.safe(obs['quotes'][c],when) else detail_gap(d,when))
    return passed


def collect(now,order,snap,held,prior):
    nominees=candidate_rows(snap,order)
    eligible,sectors,universe=r.roster(now,nominees)
    sample,groups=r.groups(eligible,sectors,universe)
    codes=sample+list(eligible)+[c for group in groups.values() for c in group]
    # Large industry lists must not exhaust the entire publication window on
    # retries. Missing quotes fail the usual coverage and individual checks.
    cutoff=min(now+timedelta(seconds=14),now.replace(second=37,microsecond=0))
    quotes=r.chunks(codes,deadline=cutoff) if codes else {}
    first=r.clock()
    obs=dict(order=order, close={c:nominees[c]['dailyClose'] for c in order},
             firstAt=first.isoformat(),industries={c:sectors[c] for c in eligible},
             groups=groups,sample=sample,universe=len(universe),prior=prior,quotes=quotes)
    m,peers,blocks,_=screen(obs)
    # Keep the entire shortlist at the price and industry stages. Detail calls
    # run in daily priority order, bounded by the *same* fresh quote window.
    with ThreadPoolExecutor(4) as pool:
        def get(c):
            now_at=r.clock()
            if ((now_at-first).total_seconds()>=14 or now_at>=now.replace(second=43,microsecond=0)
                    or not r.fresh(quotes[c]['source_time'],now_at)):
                return None
            d=detail(c,first)
            return dict(d,prices=(d.get('prices') or [])[-6:])
        fetched=dict(zip(peers,pool.map(get,peers)))
        obs['deferred']=[c for c,d in fetched.items() if d is None]
        obs['minutes']={c:d for c,d in fetched.items() if d is not None}
    obs['detailAt']=r.clock().isoformat()
    passed=intraday(obs,m,peers,blocks)
    wanted=list(dict.fromkeys([*held,*passed]))
    quotes=r.fetch_quotes(wanted,include_held=True) if wanted else {}
    obs['endAt']=r.clock().isoformat()
    # Held-only prices are used in portfolio valuation, not in the market archive.
    obs['final']={c:q for c,q in quotes.items() if c in passed}
    marks={c:quotes[c] for c in held if quotes.get(c) and quotes[c]['code']==c
           and r.fresh(quotes[c]['source_time'],r.stamp(obs['endAt']),20)}
    return obs,marks


def rank_score(rank, peer, facts, quote):
    """Relative ordering only, not a calibrated probability or return forecast."""
    daily=(16-rank)/15
    breadth=(peer['up']+(peer['up5'] if peer['up5'] is not None else peer['up']))/200
    pulse=min(1.,facts['flow3']/max(1.,facts['flow5']))
    step=min(1.,max(0.,(facts['path'][-1]/facts['path'][-2]-1)/.005))
    spread=max(0.,1.-(quote['ask1']/quote['bid1']-1)/.005)
    return round(100*(.40*daily+.25*breadth+.15*pulse+.10*step+.10*spread),5)


def confirmed(obs,info):
    m,peers,blocks,prices=screen(obs)
    info.update(market=m,sourceTime=obs['firstAt'],fresh=len(prices),universe=obs['universe'],
                checked=len(obs['industries']),details=len(obs['minutes']),peerCandidates=len(peers))
    passed=intraday(obs,m,peers,blocks)
    t=r.stamp(obs['endAt'])
    items={}
    for c,facts in passed.items():
        q=obs['final'].get(c)
        if (not r.fresh(obs['firstAt'],t,30) or not r.can_publish(obs['quotes'][c],q,facts,t)
                or not r.fresh(q['source_time'],t,20)):
            blocks[c]='二次报价过期或买点已变化'
            continue
        rank=obs['order'].index(c)+1
        selection=info.get('selection')
        # For this model, price confirmation is a gate, not a new ranking.
        score=(round(100*(len(obs['order'])-rank+1)/len(obs['order']),5)
               if selection else rank_score(rank,peers[c],facts,q))
        facts.update(priceSource='sina',flowSource='tencent')
        why=f"日线第{rank}名，同业上涨{peers[c]['up']:.0f}%，短时资金净流入，回踩后反弹"
        if selection and selection['route']=='fallback':
            why=quota.headline(selection)+'。'+why
        elif selection and selection.get('ranking')=='applied' and rank<=selection['reranked']:
            why=quota.mlp_growth.LABEL+' 重排 · '+why
        items[c]=dict(code=c,name=q['name'],price=q['price'],industry=obs['industries'][c],
                      bid=q['bid1'],ask=q['ask1'],askShares=q['ask_size'],source=q['source'],
                      sourceTime=q['source_time'],timing=facts,origin='index-close-v1/'+info['close'],
                      dailyRank=rank,score=score,why=why)
    info['qualified']=len(items)
    return items,blocks,prices


def context(book,snap,extra,order,allocation,seen):
    """Freeze the decision inputs. No private trade history or lot details."""
    held=set(book['positions'])
    outside=held-set(snap['codes'])
    skip={}
    if book['foreign']:
        unavailable='包含未纳入人民币估值的持仓'
    elif outside-set(extra):
        unavailable='池外持仓资料不完整'
    elif book.get('referenceCapital') is None:
        unavailable='预算不可用'
    elif not allocation:
        unavailable='缺少持仓有效估值或预算不足'
    else:
        unavailable=''
    for c in order:
        if c in held:
            skip[c]='已登记持仓'
        elif held.intersection(snap['conflicts'][c]) or any(c in extra[j]['conflicts'] for j in outside if j in extra):
            skip[c]='与登记持仓相关性过高或证据不足'
    return dict(base=snap['cap'],held=len(held),seen=sorted(seen),skip=skip,unavailable=unavailable,
                conflicts={c:sorted(set(snap['conflicts'][c])&set(order)) for c in order},
                quality={c:snap['dynamic']['stocks'][c].get('q') for c in order},
                allocation={k:allocation[k] for k in ('state','equity','room','peak','residual')} if allocation else None)


def select(ctx,items,cap,mode_name,blocks,fixed=False):
    # A notice is not a purchase. Only the daily publication quota uses seen.
    available=max(0,min(5-ctx['held'],cap-(0 if fixed else len(ctx['seen']))))
    if not items:return []
    allocation=ctx['allocation']
    if ctx['unavailable'] or not allocation:
        blocks.update({c:ctx['unavailable'] or '估值不可用' for c in items})
        return []
    allocation=dict(allocation)
    # Keep the original portfolio ceiling, even if the tape strengthens.
    if mode_name=='保守':
        allocation['state']=max(-2,min(-1,allocation['state']))
    elif mode_name=='积极' and allocation['state']>=0 and allocation['equity']>=.92*allocation['peak']:
        allocation['state']=min(2,allocation['state']+1)
    compact={'dynamic':{'stocks':{c:dict(q=ctx['quality'][c]) for c in items}}}
    if ctx.get('selection'):
        order=sorted(items,key=lambda c:(items[c]['dailyRank'],c))
    else:
        order=sorted(items,key=lambda c:(-items[c]['score'],items[c]['dailyRank'],c))
    accepted=[]
    chosen=[]
    industries=set()
    for c in order:
        industry=items[c]['industry']
        if c in ctx['skip']:
            blocks[c]=ctx['skip'][c]
        elif not fixed and c in ctx['seen']:
            blocks[c]='今日已提醒或送达待确认'
        elif not fixed and ctx['quality'][c] is None:
            blocks[c]='缺少日线动态评分'
        elif len(chosen)>=available:
            blocks[c]='登记持仓已达上限' if ctx['held']+len(chosen)>=5 else '今日新推荐名额已达上限'
        elif industry in industries:
            blocks[c]='本轮同行业已有入选'
        elif any(j in ctx['conflicts'][c] or c in ctx['conflicts'][j] for j in chosen):
            blocks[c]='与本轮入选股票相关性过高'
        else:
            # A failed lot/budget check must not occupy rank, industry or quota.
            trial=plan.plan(chosen+[c],items,allocation,compact,fixed=fixed)
            if len(trial)==len(chosen)+1 and trial[-1]['code']==c:
                chosen.append(c)
                industries.add(industry)
                accepted=trial
            else:
                blocks[c]='余额或仓位不足一万元整手'
    return accepted


def decide(obs,ctx,info):
    """Deterministic replay entry. It never contacts providers or submits anything."""
    selection=ctx.get('selection')
    if selection:
        if (selection.get('version')!=quota.MODEL or selection.get('asof')!=info['close']
                or selection.get('route') not in ('base','empty','fallback')
                or (selection['route']=='fallback' and (not selection.get('warm') or selection.get('baseCount')!=0 or len(obs['order'])!=1))
                or (selection['route']=='base' and (not obs['order'] or len(obs['order'])!=selection['baseCount']))
                or (selection['route']=='empty' and (obs['order'] or selection['baseCount']))):
            raise ValueError('inconsistent selection')
        info['selection']=selection
    items,blocks,prices=confirmed(obs,info)
    kind,cap=mode(info['market'],ctx['base'])
    if selection and selection['route']=='fallback':cap=min(cap,1)
    info.update(mode=kind,cap=cap,candidates=len(obs['order']),used=len(ctx['seen']),
                heldCount=ctx['held'],coreCandidates=obs['order'],fixedCandidates=obs['order'])
    info['primary']=select(ctx,items,cap,kind,blocks)
    info['shadow']=select(ctx,items,cap,kind,{},fixed=True)
    info['rejections']=dict(Counter(blocks.values()).most_common())
    info['exclusions']=blocks
    out=[]
    for idea in info['primary']:
        hit=items[idea['code']]
        out.append(dict(hit,model='coreadd',trial=True,rank=len(out)+1,
                        referenceTarget=idea['target'],referenceShares=idea['shares'],
                        referenceWeight=idea['amount']/ctx['allocation']['equity'],
                        registrationRequired=True))
    if not obs['order']:
        info.update(status='reviewed',reason='上一交易日收盘筛选无候选，本轮无需逐股检查')
    elif not obs['industries']:
        info.update(status='no_current_candidates',reason='缺少有效的行业映射或市场样本')
    elif not info['market']:
        info.update(status='insufficient_market',reason='盘中有效行情覆盖不足，暂停新增推荐')
    elif ctx['unavailable']:
        info.update(status='unverified_exposure',reason=ctx['unavailable']+'，暂停新增推荐')
    elif out:
        info['reason']='已通过复核，等待提交'
    elif ctx['held']>=5:
        info['reason']='登记持仓已达上限，暂不新增'
    elif len(ctx['seen'])>=cap:
        info['reason']='今日新推荐名额已用完，仍继续复核'
    else:
        info['reason']='本轮没有通过全部条件的新标的'
    if selection:
        info['reason']=quota.headline(selection)+'。'+info['reason']
    return out,prices


def assess(now,folder,prior,seen,simulate=False):
    info=initial(now,seen)
    book=read_registered(folder,now)
    def stop(status,reason):
        return [],dict(info,status=status,reason=reason),{},None,None
    if not book['ok']:
        return stop('ledger_unavailable','持仓记录暂不可用，已暂停新增推荐')
    info.update(revision=book['revision'],budgetRevision=book.get('budgetRevision'),
                heldCount=len(book['positions']))
    snap=load(now,folder)
    if not snap:
        return stop('awaiting_verified_close','缺少有效的前一交易日收盘数据')
    snap=quota.activate(snap)
    if snap is None:
        return stop('quota_unavailable','仅行情回暖递补的收盘数据未通过核验，暂停新增推荐')
    order=list(snap['order'])
    info.update(close=snap['asof'],pool=len(snap['codes']),candidates=len(order))
    extra=supplement(snap,book,folder,fetch=not simulate)
    obs,marks=collect(now,order,snap,book['positions'],prior)
    a=plan.allocation(book,snap,extra,{c:x['price'] for c,x in marks.items()},pilot.peak(folder,book))
    ctx=context(book,snap,extra,order,a,seen)
    ctx['selection']=quota.describe(snap)
    info.update(markTimes=[x['source_time'] for x in marks.values()],allocation=a)
    outgoing,prices=decide(obs,ctx,info)
    if not same_version(folder,book['version'],r.clock()):
        return stop('book_changed','复核期间登记持仓或预算有变，等待下一轮')
    packet=dict(strategy=VERSION,close=snap['asof'],obs=obs,context=ctx,
                expected=[x['code'] for x in outgoing])
    return outgoing,info,prices,book['version'],packet


def archive(db,slot,packet):
    raw=json.dumps(packet,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()
    db.execute('CREATE TABLE IF NOT EXISTS replay_440_v2(slot TEXT PRIMARY KEY,sha TEXT,body BLOB)')
    db.execute('INSERT INTO replay_440_v2 VALUES(?,?,?)',
               (slot,hashlib.sha256(raw).hexdigest(),zlib.compress(raw,3)))
    cutoff=(r.stamp(slot)-timedelta(days=120)).date().isoformat()
    db.execute('DELETE FROM replay_440_v2 WHERE slot<?',(cutoff,))


def replay(slot,digest,packed):
    raw=zlib.decompress(packed)
    if hashlib.sha256(raw).hexdigest()!=digest:raise ValueError('replay integrity')
    p=json.loads(raw)
    if p['strategy']!=VERSION or p['close']>=slot[:10] or p['obs']['firstAt'][:10]!=slot[:10]:
        raise ValueError('unexpected replay vintage')
    info=initial(r.stamp(slot),p['context']['seen'])
    info['close']=p['close']
    out,_=decide(p['obs'],p['context'],info)
    return dict(slot=slot,consistent=p['expected']==[x['code'] for x in out],computed=out,review=info)
