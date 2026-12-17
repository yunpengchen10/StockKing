"""Single-provider observations of committed picks. Never modifies Stock King data."""
from collections import defaultdict
from datetime import datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import re
import time

import requests

if __package__:
    from . import publication_feedback as fb
else:
    import publication_feedback as fb


SCHEMA = 'intraday-single-source-v1'
MINUTE = 'https://web.ifzq.gtimg.cn/appstock/app/minute/query'
DAY = 'https://web.ifzq.gtimg.cn/appstock/app/fqkline/get'
VERSIONS = ('strategy-channels-v5', 'strategy-channels-v6', 'strategy-channels-v7','strategy-channels-v8')
SYMBOL = re.compile(r'(?:00|30|60|68)[0-9]{4}')
COOLDOWN = 60


def _now():
    return datetime.now(fb.TZ)


class Invalid(ValueError):
    """Stable reason for a rejected source packet."""


def _get(url, params):
    deadline = time.monotonic() + 5
    headers = {'User-Agent': 'StockKingPublicQuotes/1.0', 'Cache-Control': 'no-cache',
               'Referer': 'https://gu.qq.com/'}
    with requests.Session() as client:
        client.trust_env = False
        with client.get(url, params=params, headers=headers, timeout=(1.6, 2.2), stream=True,
                        allow_redirects=False) as response:
            if response.status_code != 200:
                raise Invalid('http_error')
            body = bytearray()
            for part in response.iter_content(16384):
                if time.monotonic() > deadline or len(part) + len(body) > 1024 * 1024:
                    raise Invalid('response_limits')
                body.extend(part)
    return json.loads(body), sha256(body).hexdigest(), _now()


def _packet(payload, symbol, cutoff, fetched):
    if payload.get('code') not in (0, '0'):
        raise Invalid('source_error')
    data = payload['data'].get(symbol)
    if not data:
        raise Invalid('symbol_mismatch')
    qt = data.get('qt', {}).get(symbol)
    if not qt or qt[2] != symbol[2:]:
        raise Invalid('symbol_mismatch')
    if not re.fullmatch('[0-9]{14}', str(qt[30])):
        raise Invalid('missing_source_time')
    source = datetime.strptime(str(qt[30]), '%Y%m%d%H%M%S').replace(tzinfo=fb.TZ)
    if source.date() != cutoff.date() or fetched.date() != cutoff.date():
        raise Invalid('date_mismatch')
    if source > fetched:
        raise Invalid('future_quote')
    last, op, volume, hi, lo = (fb.positive(qt[k]) for k in (3,5,6,33,34))
    if not volume:
        raise Invalid('no_session_volume')
    if not (last and op and hi and lo and lo <= min(last,op) <= max(last,op) <= hi):
        raise Invalid('invalid_quote')
    return data, source, (op, hi, lo, last)


def _rows(packet, day):
    sessions = packet['data']
    if isinstance(sessions, dict):
        sessions = [sessions]
    matches = [s for s in sessions if isinstance(s, dict) and str(s.get('date')) == day.strftime('%Y%m%d')]
    if len(matches) != 1:
        raise Invalid('date_mismatch' if not matches else 'session_conflict')
    rows = {}
    for line in matches[0]['data']:
        parts = line.split() if isinstance(line, str) else []
        if not parts or not re.fullmatch('[0-9]{4}', parts[0]):
            continue
        key = parts[0]
        h, m = int(key[:2]), int(key[2:])
        if m >= 60 or not (570 <= h*60+m <= 690 or 780 <= h*60+m <= 900):
            continue
        row = tuple(fb.positive(x) for x in parts[1:4])
        if key in rows and rows[key] != row:
            rows[key] = None
        else:
            rows[key] = row
    if not rows:
        raise Invalid('missing_minutes')
    return rows


def _bar(rows, target, source, fetched, cutoff, limits):
    """Use end labels only and never borrow another minute's price."""
    key = target.strftime('%H%M')
    if target > cutoff:
        return dict(status='pending')
    if target > min(source, fetched):
        return dict(status='incomplete_minute')
    if key not in rows:
        return dict(status='missing_minute')
    # The latest label can still be ticking. Lunch and close have no next
    # minute in their session, so require a completed session quote and grace.
    if key in ('1130', '1500'):
        if min(fetched, cutoff) < target + timedelta(minutes=1):
            return dict(status='incomplete_minute')
    else:
        following = rows.get((target + timedelta(minutes=1)).strftime('%H%M'))
        if not following or len(following) != 3 or not all(following):
            return dict(status='missing_completion_marker')
    prev = (target - timedelta(minutes=1)).strftime('%H%M')
    if key == '1301' and '1300' not in rows:
        prev = '1130'  # Cumulative counters span the break.
    if prev not in rows:
        return dict(status='missing_volume_baseline')
    if rows[key] is None or rows[prev] is None:
        return dict(status='minute_conflict')
    if not all(len(rows[k]) == 3 and all(rows[k]) for k in (prev,key)):
        return dict(status='invalid_minute')
    price, lots, amount = rows[key]
    dv, da = lots-rows[prev][1], amount-rows[prev][2]
    if dv == da == 0:
        return dict(status='no_trades')
    if min(dv,da) <= 0 or not limits[2]-.005 <= price <= limits[1]+.005:
        return dict(status='minute_conflict')
    return dict(status='observed', price=price, volumeLots=dv, amountCny=round(da,2),
                evidence='single_source_minute')


def _close(packet, cutoff, source, fetched, limits):
    end = cutoff.replace(hour=15,minute=0,second=0,microsecond=0)
    if source < end or min(fetched,cutoff) < end + timedelta(minutes=1):
        return dict(status='unconfirmed_close')
    # The empty adjustment argument and exact 'day' key select unadjusted bars.
    # Never fall back to a previous date, qfqday, hfqday or the latest quote.
    bars = [b for b in packet.get('day', []) if b and b[0] == end.date().isoformat()]
    if len(bars) != 1:
        return dict(status='missing_daily_close' if not bars else 'close_conflict')
    op, close, hi, lo, volume = (fb.positive(bars[0][k]) for k in (1,2,3,4,5))
    if not (volume and op and close and hi and lo and lo <= min(op,close) <= max(op,close) <= hi):
        return dict(status='invalid_daily_close')
    if any(abs(a-b) >= .005 for a,b in zip((op,hi,lo,close),limits)):
        return dict(status='close_conflict')
    return dict(status='observed', price=close, evidence='single_source_daily_close')


def _fetch(symbol, wanted, cutoff, daily):
    url, params = (DAY, {'param': symbol + ',day,,,5,'}) if daily else (MINUTE, {'code': symbol})
    try:
        payload, checksum, fetched = _get(url, params)
        packet, source, limits = _packet(payload, symbol, cutoff, fetched)
        if daily:
            result = {'close': _close(packet, cutoff, source, fetched, limits)}
        else:
            rows = _rows(packet, cutoff.date())
            result = {key:_bar(rows, target, source, fetched, cutoff, limits) for key,target in wanted.items()}
        for point in result.values():
            point.update(sourceTime=source.isoformat(), fetchedAt=fetched.isoformat(),
                         responseHash=checksum, high=limits[1], low=limits[2])
        return result
    except Invalid as exc:
        error = str(exc)
    except (requests.RequestException,OSError):
        error = 'network_error'
    except (KeyError,TypeError,ValueError,AttributeError,IndexError,OverflowError):
        error = 'malformed_response'
    return {key:dict(status=error, fetchedAt=_now().isoformat()) for key in wanted}


def _runs(pub, cutoff, extra):
    runs = []
    with fb.readonly(pub) as db:
        for run, version, raw in fb._publications(db, extra):
            if version not in (*VERSIONS, 'timing-watch-v1') and not version.startswith('opening-auction-'):
                continue
            doc = json.loads(raw)
            when = fb.stamp(doc.get('publishedAt'))
            if doc.get('status') != 'published' or not when or when.date() != cutoff.date() or when > cutoff:
                continue
            if run != doc.get('runId') or version != doc.get('version'):
                raise ValueError('inconsistent publication identity')
            if version == 'timing-watch-v1':
                if doc.get('scanSlot') != 'watch' or doc.get('official') is not False:
                    raise ValueError('invalid watch')
                scope = 'watch'
            else:
                scope = 'official' if doc.get('official') is True else 'manual' if doc.get('official') is False else 'unknown'
            runs.append(dict(runId=run, version=version, scope=scope, slot=doc.get('scanSlot'),
                             publishedAt=when.isoformat(),
                             items=[fb.observe(doc, item, cutoff, None) for item in doc['items']]))
    return runs


def _load(path, cutoff):
    if path.is_file():
        try:
            old = json.loads(path.read_bytes())
            if (old['schema'] == SCHEMA and old['day'] == cutoff.date().isoformat()
                    and old['digest'] == fb.digest(old['quotes'])):
                if fb.stamp(old['asOf']) > cutoff:
                    return None
                return old['quotes']
        except (ValueError,TypeError,KeyError):
            pass
    return {}


def _refresh(wanted, cache, cutoff):
    """Deduplicate symbols, rate-limit failures, and refresh old intraday marks at close."""
    calls, reuses = 0, 0
    deadline, earliest = time.monotonic() + 100, 0
    finish = cutoff.replace(hour=15,minute=1,second=0,microsecond=0)
    for code, keys in sorted(wanted.items()):
        symbol = ('sh' if code.startswith('6') else 'sz') + code
        stored = cache.setdefault(code, {})
        for daily in (False,True):
            group = {k:v for k,v in keys.items() if (k == 'close') == daily}
            if not group:
                continue
            if daily and cutoff < finish:
                continue
            recent = max((fb.stamp(v.get('attemptedAt') or v['fetchedAt']) for k,v in stored.items()
                          if (k == 'close') == daily and fb.stamp(v.get('fetchedAt'))), default=None)
            good = all(stored.get(k,{}).get('status') in ('observed','price_revision_conflict') for k in group)
            if (recent and (_now()-recent).total_seconds() < COOLDOWN) or (
                    good and (cutoff < finish or (recent and recent >= finish))):
                reuses += 1
                continue
            if time.monotonic() >= deadline:
                for k in group:
                    stored.setdefault(k, dict(status='fetch_budget_exhausted'))
                continue
            delay = earliest - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            new = _fetch(symbol,group,cutoff,daily)
            calls += 1
            earliest = time.monotonic() + .18
            for key,point in new.items():
                previous = stored.get(key,{})
                if previous.get('status') == 'price_revision_conflict':
                    continue
                if previous.get('status') == 'observed':
                    if point['status'] in ('minute_conflict','session_conflict','close_conflict',
                                           'no_trades','invalid_minute','invalid_daily_close'):
                        point.update(status='price_revision_conflict', previousPrice=previous['price'])
                    elif point['status'] != 'observed':
                        point = dict(previous, refreshStatus=point['status'], attemptedAt=point.get('fetchedAt'))
                    elif previous['price'] != point['price']:
                        point.update(status='price_revision_conflict', previousPrice=previous['price'])
                stored[key] = point
    return calls,reuses


def _fill(item, horizon, point, mark, marks):
    status = mark.get('status','not_refreshed')
    for k in ('fetchedAt','sourceTime','refreshStatus','attemptedAt'):
        if k in mark:
            point[k] = mark[k]
    if status != 'observed':
        point['status'] = status
        return
    if not mark['low']-.005 <= item['referencePrice'] <= mark['high']+.005:
        point['status'] = 'reference_outside_range'
        return
    if horizon == 'close' or fb.stamp(point['targetAt']).strftime('%H%M') == '1500':
        other = marks.get('1500' if horizon == 'close' else 'close',{})
        if (other.get('status') in ('price_revision_conflict','close_conflict')
                or (other.get('status') == 'observed' and abs(other['price'] - mark['price']) >= .005)):
            point['status'] = 'close_conflict'
            return
        if horizon != 'close' and other.get('status') != 'observed':
            point['status'] = 'unconfirmed_close'
            return
    fb.observed(point, item['referencePrice'], mark['price'], 'tencent', mark['evidence'],
                fb.stamp(mark['fetchedAt']))


def update_intraday(data_dir, as_of, report_dir, extra=None):
    """Use a same-day target cutoff. Supply the full committed watch list on each update."""
    cutoff, now = fb.stamp(as_of), _now()
    if not cutoff or cutoff > now:
        raise ValueError('as_of must be timezone aware and not in the future')
    if cutoff.date() != now.date():
        return dict(status='not_today')
    day = cutoff.date().isoformat()
    path = Path(report_dir) / ('daily-' + day + '.json')
    pub = Path(data_dir) / 'published-picks-v1.sqlite3'
    if not pub.is_file():
        return dict(status='source_unavailable')
    cache = _load(path, cutoff)
    if cache is None:
        return dict(status='newer_report_exists')
    runs = _runs(pub,cutoff,extra)
    wanted, work = defaultdict(dict), []
    for run in runs:
        for item in run['items']:
            code = item['code']
            for h,p in item['points'].items():
                if p['status'] != 'missing_session':
                    continue
                if not SYMBOL.fullmatch(code):
                    p['status'] = 'unsupported_symbol'
                    continue
                t = fb.stamp(p['targetAt'])
                key = 'close' if h == 'close' else t.strftime('%H%M')
                wanted[code][key] = t
                work.append((item,h,p,key))
    calls, reuses = _refresh(wanted,cache,cutoff)
    for item,h,p,key in work:
        marks = cache[item['code']]
        default = 'unconfirmed_close' if key == 'close' else 'cache_cooldown'
        _fill(item,h,p,marks.get(key,dict(status=default)),marks)
    summary = fb.summarize(runs)
    for group in summary:
        close = group['horizons']['close']
        close['dailyCloseOnly'] = close['observed']
    result = dict(schema=SCHEMA, day=day, asOf=cutoff.isoformat(), checkedAt=_now().isoformat(),
                  source='tencent', verification='single_source', priceBasis='unadjusted',
                  executionVerified=False, trainingEligible=False, summary=summary,
                  rounds=len(runs), picks=sum(len(r['items']) for r in runs),
                  requests=calls, cacheHits=reuses, digest=fb.digest(cache))
    fb._write(path, dict(result, runs=runs, quotes=cache, minuteEndpoint=MINUTE, dailyEndpoint=DAY))
    return dict(result, status='updated', file=path.name)
