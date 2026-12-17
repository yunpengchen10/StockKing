"""Portfolio overlays only. Nothing in this module can create a trade or a lot."""
from __future__ import annotations
import math
from .decisions import reason

CAPITAL=100000.
MINIMUM=10000.


def _charge(value, sell=False):
    return round(max(5.,.0003*value),2)+round(.00001*value,2)+(round(.0005*value,2) if sell else 0.)


def close_value(snap,extra,code):
    return snap['stocks'].get(code) or extra.get(code) or {}


def allocation(book,snap,extra,marks=None,high=0):
    """Reference amounts only. No entry in the notification log is a fill."""
    if not book.get('ok') or not snap or book.get('foreign'):
        return None
    base=book.get('referenceCapital',CAPITAL)
    if base is None:return None
    pos=book['positions']
    gross=0.
    for code,p in pos.items():
        stock=close_value(snap,extra,code)
        if not stock or (stock.get('lastAction') and p['first_bought']<stock['lastAction']):
            return None
        price=stock['close'] if marks is None else marks.get(code)
        if not price or not math.isfinite(price) or price<=0:return None
        gross+=price*p['quantity']
    # One purchase charge per registered lot, one sale charge per fill. A partial
    # sale preserves the price of its consumed slice even if the balance is edited.
    sales=[s for s in book['sales'] if s['currency']=='CNY']
    purchases={}
    active=set()
    for code,p in pos.items():
        key=(code,p['first_revision'])
        active.add(key)
        purchases[key]={lot['id']:lot['amount_units'] for lot in p['lots']}
    sold={}
    sell_fees=0.
    for s in sales:
        key=(s['code'],s['first_revision'])
        lots=purchases.setdefault(key,{})
        for a in s['allocations']:
            lots[a['id']]=lots.get(a['id'],0)+a['amount_units']
        charge=_charge(s['proceeds'],True)
        sell_fees+=charge
        # Reinsert the key to keep final sale order even when positions overlap.
        sold[key]=sold.pop(key,0.)+s['gross_pnl']-charge
    buy_fees={key:sum(_charge(v/10000) for v in lots.values())
              for key,lots in purchases.items()}
    fees=sell_fees+sum(buy_fees.values())
    residual=base+book['realized_gross']-book['cost_total']-fees
    equity=residual+gross
    if equity<=0:return None
    high=max(base,equity,high)
    # Removed balances have no execution evidence. Corrections after a sale
    # also make whole-cycle feedback ambiguous. Actual fills still affect fees.
    incomplete=set(active)
    started=set()
    for event in book['history']:
        if event['currency']!='CNY':continue
        key=(event['code'],event['first_revision'])
        if event['action']=='sell':
            started.add(key)
        elif event['action'] in ('remove','archive') or (event['action']=='edit' and key in started):
            incomplete.add(key)
    closed={key:round(value-buy_fees[key],4) for key,value in sold.items() if key not in incomplete}
    last=list(closed.values())[-10:]
    weak=len(last)==10 and sum(last)<0 and sum(x>0 for x in last)<=3
    state=max(-2,int(snap['dynamic']['state'])-int(weak or equity<.92*high))
    ceiling=(.60,.72,.85,.92,.98)[state+2]
    room=max(0.,min(residual,ceiling*equity-gross))
    return dict(state=state,ceiling=ceiling,equity=round(equity,2),peak=round(high,2),
                gross=round(gross,2),room=round(room,2),residual=max(0.,round(residual,2)),
                referenceOnly=True,base=base,revision=book['revision'],
                peakKey=book.get('peakKey','default'),budgetRevision=book.get('budgetRevision',0))


def shortlist(book,snap,extra,fixed=False):
    if not book.get('ok') or not snap or book.get('foreign'):return []
    held=set(book['positions'])
    if len(held)>=5:return []
    outside=held-set(snap['codes'])
    if outside-set(extra):return []
    cap=snap['cap']+int(not fixed and snap['dynamic']['trend'] and snap['cap']>=2)
    selected=[]
    for c in snap['order']:
        if c in held or c not in snap['stocks']:continue
        if not fixed and snap['dynamic']['stocks'].get(c,{}).get('q') is None:continue
        if (held|set(selected)).intersection(snap['conflicts'][c]):continue
        if any(c in extra[j]['conflicts'] for j in outside):continue
        selected.append(c)
        if len(selected)>=min(cap,5-len(held)):break
    return selected


def size(price,target,budget):
    if not math.isfinite(price) or price<=0:return None
    lot=round(price*100)
    if lot<=0 or budget<MINIMUM:return None
    n=min(int(budget//lot),max(math.ceil(MINIMUM/lot),int(target//lot)))
    while n>0 and n*lot+_charge(n*lot)>budget:n-=1
    if n*lot<MINIMUM:return None
    return dict(shares=n*100,amount=n*lot,fee=round(_charge(n*lot),2))


def plan(candidates,passed,alloc,snap,*,fixed=False):
    if not alloc:return []
    budget=alloc['residual' if fixed else 'room']
    out=[]
    for index,c in enumerate(candidates):
        if c not in passed:continue
        if fixed:
            target=50000.
        else:
            q=snap['dynamic']['stocks'][c]['q']
            if q is None:continue
            w=(.30,.40,.50,.55,.60)[alloc['state']+2]*(1 if not index else .6)
            if q<=1:w*=.8
            if alloc['equity']<.90*alloc['peak']:w*=.65
            target=max(MINIMUM,alloc['equity']*w)
        price=passed[c]['price']
        order=size(price,target,budget)
        if order:
            budget-=order['amount']+order['fee']
            out.append(dict(code=c,model='fixed50' if fixed else 'coreadd',
                            target=round(target,2),price=price,sourceTime=passed[c]['sourceTime'],
                            referenceOnly=True,**order))
    return out


def holding_signal(snap,extra,position,prior,day):
    """Previous close only. Current-day purchased shares are never sellable."""
    code=position['code']
    stock=close_value(snap,extra,code)
    if not stock or not position['sellable'] or abs(stock['close']-prior)>.005:return None
    active=[l for l in position['lots'] if l['date']<day]
    if sum(l['quantity'] for l in active)!=position['sellable']:return None
    first=min(l['date'] for l in active); last=max(l['date'] for l in active)
    if first<(stock.get('lastAction') or '') or last>snap['asof']:return None
    if stock.get('heldOnly') and first<stock['start']:return None
    cost=position['sellable_cost']
    def ratio(d,px):
        dividend=sum(l['quantity']*v for l in active for ex,v in stock.get('cashDays',{}).items()
                     if l['date']<ex<=d)
        return (px+dividend/position['sellable'])/cost
    relative=ratio(snap['asof'],prior)
    peak=max([1.,relative]+[ratio(d,px) for d,px in stock['peaks'] if d>=last])
    if stock.get('heldOnly'):
        why=('成本回撤6%' if relative<=.94 else
             '盈利后从峰值回落5%' if peak>=1.04 and relative<=peak*.95 else '')
    else:
        why=reason(snap,stock,relative,peak)
    partial=bool(not why and not position['has_sale'] and snap['dynamic']['state']<0
                 and peak>=1.06 and relative<.97*peak)
    return dict(asof=snap['asof'],route=snap['route'],five=snap['five'],twenty=snap['twenty'],
                reason=why or ('高位回撤且行情转弱' if partial else ''),partial=partial,
                heldOnly=bool(stock.get('heldOnly')),hold=stock.get('hold'),downRisk=stock.get('downRisk'))


def add_plan(pos,row,snap,allocation):
    if not snap or not allocation or allocation['state']<0 or pos['todayQuantity'] or pos['has_sale']:return None
    a=snap['dynamic']['stocks'].get(pos['code'])
    stock=snap['stocks'].get(pos['code'])
    adds=len(pos['lots'])-1
    if (not a or not stock or adds>=2 or a.get('q') is None
            or not (a['hold']>0 and a['downRisk']<.20 and (a.get('ma5') or 0)>0)
            or (stock.get('lastAction') and stock['lastAction']>pos['first_bought'])
            or abs(stock['close']-row['previousClose'])>.005
            or min(stock['close'],row['price'])<pos['cost']*(1.03+.03*adds)):return None
    equity=allocation['equity']
    limit=min(.15*equity,.65*equity-pos['quantity']*row['price'])
    if limit<MINIMUM:return None
    return size(row['price'],limit,min(allocation['room'],limit))
