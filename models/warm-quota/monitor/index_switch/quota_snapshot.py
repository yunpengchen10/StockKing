"""A signed-in-the-close-envelope watch overlay. Never replace the original index or holding inputs."""
import math
import re
from . import mlp_growth

MODEL='warm-quota-v1'
LABEL='仅行情回暖递补'
def attach_quota(panel, snap, model):
    from . import compute,quota_fit,registered_overlay
    daily=quota_fit.build(panel,snap,model)
    order=daily['order']
    # Correlations to owned stocks both inside and outside the 440 panel are
    # computed for the ENTIRE approved list, including any new fallback name.
    view=dict(snap,order=order)
    registered_overlay.attach(panel,view)
    daily.update(conflicts=compute._conflicts(panel,order),correlation=view['correlation'],
                 sourceDigest=snap['sourceDigest'])
    candidate = dict(snap, warmQuota=daily)
    if snap['asof'] >= mlp_growth.FIRST:
        candidate['mlpGrowth'] = mlp_growth.build(panel, candidate)
    if not activate(candidate):
        raise ValueError('inconsistent warm-quota overlay')
    snap['warmQuota'] = daily
    if 'mlpGrowth' in candidate:
        snap['mlpGrowth'] = candidate['mlpGrowth']

def activate(snap):
    """Validated, process-local candidate view. The stored v1 order remains available to other readers."""
    try:
        q=snap['warmQuota']
        if (q['version']!=MODEL or q['asof']!=snap['asof'] or q['sourceDigest']!=snap['sourceDigest']
            or type(q['warm']) is not bool or type(q['baseCount']) is not int):return None
        order=q['order'];base=snap['order'];codes=set(snap['codes'])
        if (len(codes)!=440 or not isinstance(order,list) or len(order)!=len(set(order)) or len(order)>440
            or not set(order)<=codes or not isinstance(base,list)):return None
        if q['route']=='base':
            if not order or q['baseCount']!=len(order) or order[:len(base)]!=base or q['kind']:return None
        elif q['route']=='fallback':
            if (base or q['baseCount']!=0 or len(order)!=1 or not q['warm']
                or q['kind'] not in ('breakout','group')):return None
        elif q['route']=='empty':
            if base or order or q['baseCount']!=0 or q['kind']:return None
        else:return None
        paths=q['correlation']['paths']
        if (q['correlation']['days']!=snap['correlation']['days'] or len(q['correlation']['days'])!=61
            or set(paths)!=set(order) or set(q['conflicts'])!=set(order)):return None
        for c in order:
            st=snap['stocks'][c]
            if (not re.fullmatch('[0-9]{6}',c) or not st.get('base')
                or not math.isfinite(st['close']) or st['close']<=0
                or snap['dynamic']['stocks'][c]['q'] is None
                or len(paths[c])!=61 or paths[c][-1]!=st['close']
                or not isinstance(q['conflicts'][c],list) or not set(q['conflicts'][c])<=codes):return None
            if c in base and (snap['conflicts'][c]!=q['conflicts'][c] or snap['correlation']['paths'][c]!=paths[c]):return None
        if 'mlpGrowth' in snap:
            order = mlp_growth.priority(snap)
        elif snap['asof'] >= mlp_growth.FIRST:
            return None
        return dict(snap,order=order,conflicts=q['conflicts'],correlation=q['correlation'])
    except (KeyError,ValueError,TypeError,IndexError,AttributeError,ArithmeticError):
        return None

def describe(snap):
    q=snap['warmQuota']
    meta = {k:q[k] for k in ('version','asof','route','baseCount','warm','kind')}
    if 'mlpGrowth' in snap:
        g = snap['mlpGrowth']
        meta.update(ranker=g['version'], ranking=g['status'], reranked=len(g['ranked']))
    return meta

def headline(meta):
    if meta['route']=='fallback':
        return LABEL+' · 原名单为空，回暖后递补 1 只（'+('放量突破' if meta['kind']=='breakout' else '联动走强')+'）'
    if meta['route']=='base':
        if meta.get('ranking') == 'applied':
            return LABEL+' · '+mlp_growth.LABEL+' 重排 '+str(meta['reranked'])+' 只，共 '+str(meta['baseCount'])+' 只待复核'
        return LABEL+' · 原名单 '+str(meta['baseCount'])+' 只，本轮不递补'
    return LABEL+(' · 已回暖，无符合条件的递补股' if meta['warm'] else ' · 原名单为空，未满足回暖条件')
