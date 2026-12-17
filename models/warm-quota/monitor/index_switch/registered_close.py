"""A separate 440-stock model snapshot. The official engine's file remains unchanged."""
import hashlib
import json
from pathlib import Path
from .index_snapshot import current,root
from .registered import read_registered
from .registered_overlay import supplement,attach


def digest(snap):
    return hashlib.sha256(json.dumps(snap,sort_keys=True,allow_nan=False,
                                    separators=(',',':')).encode()).hexdigest()


def load(now, folder=None):
    folder = Path(folder or root())
    base = current(now,folder/'index-switch-v1')
    if not base:
        return None
    snap = current(now,folder/'registered-close-v1')
    if not snap or snap.get('sourceDigest')!=digest(base) or len(snap.get('codes',()))!=440:
        return None
    try:
        dyn=snap['dynamic']
        if (dyn['asof']!=base['asof'] or dyn['fitDate']>dyn['asof']
                or dyn['state'] not in (-2,-1,0,1,2)
                or snap['correlation']['days'][-1]!=dyn['asof']
                or set(snap['order'])-set(dyn['stocks'])):
            return None
        if any(snap[k]!=v for k,v in base.items()):
            return None
    except (TypeError,KeyError,IndexError):
        return None
    return snap


def refresh(folder, now, target=None):
    import numpy as np
    from . import dynamic_fit,compute,features,quota_snapshot
    folder=Path(folder)
    target=Path(target or folder)
    inp=folder/'index-switch-v1'
    doc=json.loads((inp/'latest.json').read_bytes())
    if hashlib.sha256(doc['payload'].encode()).hexdigest()!=doc['sha256']:
        raise ValueError('source integrity')
    snap=json.loads(doc['payload'])
    if snap['asof']!=now.date().isoformat() or now.hour<15 or now.weekday()>=5:
        return {'status':'awaiting_close'}
    with np.load(inp/'history.npz',allow_pickle=False) as archive:
        panel=dict(archive)
    if (list(panel['codes'])!=snap['codes'] or len(snap['codes'])!=440 or
        panel['dates'][-1]!=snap['asof']):
        raise ValueError('panel mismatch')
    for j,c in enumerate(panel['codes']):
        if c in snap['stocks'] and not np.isclose(snap['stocks'][c]['close'],panel['close'][-1,j],atol=.0001):
            raise ValueError('close mismatch')
    snap['sourceDigest']=digest(snap)
    model=features.build(panel['dates'],panel['codes'],panel)
    snap['dynamic']=dynamic_fit.evaluate(panel,snap,model)
    attach(panel,snap)
    # Keep today's holding/exit data available even if the separate new-name
    # model fails. A missing overlay cannot be mistaken for an empty list.
    try:
        quota_snapshot.attach_quota(panel,snap,model)
    except Exception as exc:
        snap.pop('warmQuota',None)
        snap['warmQuotaError']=type(exc).__name__
    if json.loads((inp/'latest.json').read_bytes())['sha256']!=doc['sha256']:
        raise ValueError('concurrent close refresh')
    dest=target/'registered-close-v1'
    dest.mkdir(parents=True,exist_ok=True)
    compute.save(dest,snap)
    book=read_registered(folder,now)
    extras=supplement(snap,book,target,fetch=True)
    if 'warmQuotaError' in snap:
        raise ValueError('warm quota unavailable: '+snap['warmQuotaError'])
    return dict(status='ready',asof=snap['asof'],state=snap['dynamic']['state'],
                selection=quota_snapshot.describe(snap),candidates=len(snap['warmQuota']['order']),
                fit=snap['dynamic']['fitDate'],registered=book['ok'],outside=len(extras))
