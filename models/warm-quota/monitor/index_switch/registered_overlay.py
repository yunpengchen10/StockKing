"""Additional registered securities are risk inputs only, never new candidates."""
import json
import math
import os
import re
import tempfile
from pathlib import Path
from statistics import correlation, StatisticsError
from .index_snapshot import root


def attach(panel, snap):
    days = list(map(str, panel['dates'][-61:]))
    if len(days) != 61 or days[-1] != snap['asof']:
        raise ValueError("session mismatch")
    codes = list(map(str, panel["codes"]))
    paths = {}
    for code in snap["order"]:
        j = codes.index(code)
        paths[code] = [float(v) if math.isfinite(v) and v > 0 and vol > 0 else None
                       for v, vol in zip(panel['close'][-61:,j], panel['volume'][-61:,j])]
    snap['correlation'] = {'days':days, 'paths':paths}


def _bars(code, days):
    # No holding quantities, dates of purchase, names, or prices transmitted.
    from watch.feeds import _request
    symbol = ('sh' if code.startswith('6') else 'sz') + code
    blob = _request('https://web.ifzq.gtimg.cn/appstock/app/fqkline/get',
                    {'param':f'{symbol},day,{days[0]},{days[-1]},120,'})
    doc = json.loads(blob)
    stock = doc['data'][symbol]
    if doc.get('code') != 0 or stock['qt'][symbol][2] != code:
        raise ValueError("unexpected instrument")
    out = {}
    for row in stock['day']:
        day = row[0]
        op, px, hi, lo, vol = map(float, row[1:6])
        if day not in days or day in out or not all(map(math.isfinite, (op,px,hi,lo,vol))):
            raise ValueError("inconsistent price history")
        if vol <= 0 or not 0 < lo <= min(op, px) <= max(op, px) <= hi:
            continue
        event = bool(row[6:])
        div = 0.
        if event and len(row)==7 and isinstance(row[6],dict) and row[6].get("cqr")==day:
            match = re.fullmatch(r'10派([0-9]+(?:[.][0-9]+)?)元',row[6].get("FHcontent",""))
            if match and float(match[1])==float(row[6].get("fh_sh",-1)):
                event,div=False,float(match[1])/10
        out[day] = [px, event, div]
    if days[-1] not in out:
        raise ValueError("incomplete close")
    return out


def _changes(path):
    return {i: b/a-1 for i,(a,b) in enumerate(zip(path,path[1:]))
            if a and b and 0 < b/a and abs(b/a-1)<.11}


def _extra(code, snap, folder, fetch):
    if not re.fullmatch(r'(?:000|001|002|003|300|301|302|600|601|603|605|688|689)[0-9]{3}', code):
        raise ValueError("unrecognised code")
    meta = snap['correlation']
    days = meta['days']
    path = Path(folder)/'held-bars'/f'{code}.json'
    data = None
    if path.is_file() and path.stat().st_size < 100000:
        try:
            obj = json.loads(path.read_bytes())
            if obj.get("schema")==2 and obj['code']==code and obj['days']==days:
                data = obj['bars']
        except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
            pass
    if data is None:
        if not fetch:
            raise ValueError('no cached data')
        data = _bars(code,days)
        path.parent.mkdir(parents=True,exist_ok=True)
        with tempfile.NamedTemporaryFile('w',dir=path.parent,delete=False,encoding='utf8') as tmp:
            json.dump(dict(schema=2,code=code,days=days,bars=data),tmp,allow_nan=False)
        os.replace(tmp.name,path)
    prices = [data.get(day,[None])[0] for day in days]
    if not prices[-1] or not all(p is None or (math.isfinite(p) and p>0) for p in prices):
        raise ValueError('invalid close')
    ret = _changes(prices)
    conflicts = []
    for candidate,series in meta['paths'].items():
        other = _changes(series)
        common = sorted(set(ret) & set(other))
        try:
            if len(common)<45 or correlation([ret[i] for i in common], [other[i] for i in common])>=.65:
                conflicts.append(candidate)
        except StatisticsError:
            conflicts.append(candidate)
    event = max((d for d, v in data.items() if v[1]), default=None)
    return dict(close=prices[-1], lastAction=event, conflicts=conflicts,
                cashDays={d:v[2] for d,v in data.items() if v[2]},
                peaks=[[d,data[d][0]] for d in days if d in data and (not event or d>=event)],
                start=days[0], heldOnly=True)


def supplement(snap, book, folder=None, fetch=False):
    """Keep the 440-symbol input unchanged and fail closed on unknown correlations."""
    if not snap or not book.get('ok'):
        return {}
    extra = {}
    for code in sorted(set(book['positions'])-set(snap['codes'])):
        try:
            extra[code]=_extra(code,snap,folder or root(),fetch)
        except (KeyError,TypeError,ArithmeticError,ValueError,IndexError,OSError,AttributeError,RecursionError):
            continue
    return extra
