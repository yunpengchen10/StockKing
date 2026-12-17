"""Standalone publication feedback. No application, provider, training or order dependencies."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from statistics import mean
import tempfile
import zlib


TZ = timezone(timedelta(hours=8))
HORIZONS = ('5m', '15m', '30m', 'close')
SCHEMA = 'publication-feedback-v1'
METHOD = 'complete-minutes-shanghai-3'
FILENAME = SCHEMA + '.json'


def stamp(value):
    try:
        dt = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        if dt.tzinfo is not None:
            return dt.astimezone(TZ)
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def positive(value):
    try:
        number = float(value)
        if not isinstance(value, bool) and math.isfinite(number) and number > 0:
            return number
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                             allow_nan=False).encode('utf8')).hexdigest()


def revision(code, day, rows):
    # Match minute_integrity.session_revision, not the repair id on an individual bar.
    keys = ('end', 'open', 'high', 'low', 'close', 'amount_cny', 'volume_shares',
            'source', 'identity_evidence', 'integrity_revision', 'corporate_action', 'no_price_limit', 'suspended')
    return digest([code, day, [{key: b.get(key) for key in keys} for b in sorted(rows, key=lambda b: b['end'])]])


def targets(published):
    """The containing partial minute is excluded. A five-minute window from 09:39:37 ends at 09:45."""
    start = published.replace(second=0, microsecond=0)
    if start < published:
        start += timedelta(minutes=1)
    midnight = start.replace(hour=0, minute=0)
    n = start.hour*60 + start.minute
    starts = [k for k in (*range(570,690), *range(780,900)) if k >= n]
    result = {f'{m}m': midnight + timedelta(minutes=starts[m-1]+1) if len(starts) >= m else None
              for m in (5, 15, 30)}
    result['close'] = midnight.replace(hour=15) if published.hour < 15 else None
    return result


def reference(doc, item, when):
    """Strictly retain the original publication clock and price, including for duplicate symbols."""
    if not when:
        return 'missing_publication_time'
    if when.weekday() >= 5 or (when.hour, when.minute) < (9,25) or when.hour >= 15:
        return 'outside_session'
    source = stamp(item.get('sourceTime'))
    price = positive(item.get('price'))
    code = item.get('code')
    if not (source and price and item.get('source') and isinstance(code, str) and re.fullmatch(r'\d{6}', code)):
        return 'missing_reference'
    if item.get('suspended'):
        return 'suspended'
    if source.date() != when.date():
        return 'cross_day_reference'
    if source > when:
        return 'future_reference'
    if (when-source).total_seconds() > 30:
        return 'stale_reference'
    as_of = stamp(doc.get('asOf'))
    if not as_of or not (source <= as_of <= when):
        return 'invalid_reference_clock'
    if doc['version'] == 'timing-watch-v1' and doc.get('scanSlot') == 'watch':
        return 'verified_watch'
    if doc['version'].startswith('opening-auction-'):
        auction = item.get('auctionEvidence') or {}
        available = stamp(auction.get('availableAt'))
        if not (auction.get('kind') == 'opening_print' and auction.get('code') == code
                and auction.get('source') == item['source'] and stamp(auction.get('sourceTime')) == source
                and available and source <= available <= as_of and source.hour == 9 and source.minute == 25
                and positive(auction.get('price')) == price and positive(auction.get('amountCny'))
                and positive(auction.get('volumeShares'))):
            return 'invalid_auction'
        return 'verified_auction'
    check = item.get('referenceCheck') or {}
    entry = check.get('entry') or {}
    checked, scan = stamp(check.get('checkedAt')), stamp(doc.get('scanAsOf'))
    if not (checked and scan and scan.date() == when.date() and scan <= checked == as_of
            and (scan.hour < 12) == (when.hour < 12) and (when-scan).total_seconds() <= 180
            and checked == stamp(doc.get('referenceCheckedAt'))
            and entry.get('code') == code and entry.get('eligible') is True and entry.get('source') == item['source']
            and positive(entry.get('price')) == price and stamp(entry.get('sourceTime')) == source
            and entry.get('limitSource') and entry.get('bookSource')):
        return 'unverified_recheck'
    for key in ('sourceTime', 'bookSourceTime', 'limitSourceTime'):
        t = stamp(entry.get(key))
        if not (t and t <= checked and 0 <= (when-t).total_seconds() <= 30):
            return 'unverified_recheck'
    return 'verified_recheck'


def ohlc(row):
    op, hi, lo, close = [positive(row.get(key)) for key in ('open','high','low','close')]
    return bool(op and hi and lo and close and lo <= min(op, close) <= max(op, close) <= hi)


def family(name):
    text = str(name).lower()
    return next((p for p in ('sina', 'tdx', 'tencent', 'eastmoney', 'tushare') if p in text), text)


def verified_session(row, code, day, now):
    if not row:
        return 'missing_session', None
    status, ver, updated, raw, payload = row
    if status == 'tainted':
        return 'tainted', None
    if status != 'verified' or not ver or not raw or not payload:
        return 'unverified_session', None
    try:
        anchor = json.loads(raw)
        known, observed, changed = map(stamp, (anchor.get('known_at'), anchor.get('observed_at'), updated))
        if not (known and observed and changed and observed <= known and known <= changed):
            return 'missing_evidence_clock', None
        if changed > now:
            return 'evidence_not_yet_known', None
        if anchor.get('suspended'):
            return 'suspended', None
        if not (anchor.get('code') == code and anchor.get('day') == day and anchor.get('source')
                and anchor.get('price_basis') == 'unadjusted' and ohlc(anchor)):
            return 'invalid_anchor', None
        if anchor.get('source_time') is not None:
            vendor_time = stamp(anchor['source_time'])
            if not vendor_time or vendor_time.date().isoformat() != day or vendor_time > observed:
                return 'invalid_anchor', None
        if anchor.get('kind') == 'daily_ohlc' and anchor.get('complete') is True:
            through = stamp(day + 'T15:00:00+08:00')
            if anchor.get('source_time') is not None and vendor_time < through:
                return 'invalid_anchor', None
        elif anchor.get('kind') == 'quote_prefix':
            through = stamp(anchor.get('source_time'))
        else:
            return 'invalid_anchor', None
        if not through or through.date().isoformat() != day or through > observed:
            return 'invalid_anchor', None
        bars = json.loads(zlib.decompress(payload))
        if not isinstance(bars, list) or not bars or revision(code, day, bars) != ver:
            return 'revision_conflict', None
        end_map = {}
        for b in bars:
            t = stamp(b.get('end'))
            if not (t and t.date().isoformat() == day and t.second == t.microsecond == 0
                    and (570 < t.hour*60+t.minute <= 690 or 780 < t.hour*60+t.minute <= 900)):
                return 'invalid_minute_clock', None
            if t in end_map or b.get('conflicting_observations') or b.get('data_quality_status') == 'tainted':
                return 'minute_conflict', None
            if family(b.get('source')) == family(anchor['source']):
                return 'dependent_anchor', None
            if b.get('corporate_action') or b.get('no_price_limit'):
                return 'exceptional_session', None
            end_map[t] = b
        return None, (anchor, through, changed, ver, end_map)
    except (ValueError, TypeError, KeyError, AttributeError, zlib.error, OverflowError):
        return 'malformed_session', None


def observed(r, price, target_price, source, evidence, known, **details):
    diff = target_price - price
    r.update(status='observed', price=target_price, changePct=round(100 * diff/price, 8),
             direction='up' if diff > 0 else 'down' if diff < 0 else 'flat',
             source=source, evidence=evidence, knownAt=known.isoformat(), **details)


def check_point(r, h, when, target, now, price, code, session):
    anchor, through, changed, ver, bars = session
    r.update(revision=ver, anchorSource=anchor['source'], anchorAt=through.isoformat())
    if through < target:
        return 'insufficient_anchor'
    if not float(anchor['low'])-.005 <= price <= float(anchor['high'])+.005:
        return 'reference_outside_range'
    if any(bar.get('suspended') for t, bar in bars.items() if when < t <= target):
        return 'suspended'
    b = bars.get(target)
    full = h == 'close' and anchor['kind'] == 'daily_ohlc'
    if not b:
        if full:
            observed(r, price, float(anchor['close']), anchor['source'], 'daily_close_only', changed)
            return 'observed'
        return 'missing_minute'
    meta = b.get('identity_evidence') or {}
    market = int(code.startswith('6'))
    if not (meta.get('status') == 'provider_reply_checked' and meta.get('response_code') == code
            and meta.get('requested_code') == code and str(meta.get('period')) == '1'
            and meta.get('response_market') == meta.get('requested_market') == market
            and meta.get('page_cursor_checked') is True and b.get('source') and ohlc(b)):
        return 'invalid_minute'
    fetched = stamp(b.get('fetched_at'))
    if not fetched or fetched < target:
        return 'incomplete_minute'
    if fetched > now:
        return 'evidence_not_yet_known'
    if not positive(b.get('volume_shares')) or not positive(b.get('amount_cny')):
        return 'no_trades'
    if float(b['low']) < float(anchor['low'])-.005 or float(b['high']) > float(anchor['high'])+.005:
        return 'minute_conflict'
    if h == 'close' and (not full or abs(float(b['close']) - float(anchor['close'])) >= .005):
        return 'close_conflict' if full else 'unverified_close'
    observed(r, price, float(b['close']), b['source'], 'verified_minute', max(changed, fetched),
             fetchedAt=fetched.isoformat())
    return 'observed'


def observe(doc, item, now, row):
    when, src = stamp(doc.get('publishedAt')), stamp(item.get('sourceTime'))
    price, code = positive(item.get('price')), item.get('code')
    status = reference(doc, item, when)
    verified = status in ('verified_recheck', 'verified_auction', 'verified_watch')
    reason, session = verified_session(row, code, when.date().isoformat(), now) if verified else (status, None)
    points = {}
    schedule = targets(when) if when else {}
    for h in HORIZONS:
        t = schedule.get(h)
        result = dict(targetAt=t.isoformat() if t else None, changePct=None, direction=None)
        flag = reason
        if verified:
            if t is None:
                flag = 'outside_same_day'
            elif t > now:
                flag = 'pending'
            elif session:
                flag = check_point(result, h, when, t, now, price, code, session)
        result['status'] = flag
        points[h] = result
    return dict(code=code, name=item.get('name'), rank=item.get('rank'), referencePrice=price,
                referenceSource=item.get('source'), referenceTime=item.get('sourceTime'),
                referenceAgeSeconds=round((when-src).total_seconds(), 6) if when and src else None,
                referenceStatus=status, points=points)


def summarize(runs):
    groups = defaultdict(list)
    for run in runs:
        groups[run['version'], run['scope']].append(run)
    output = []
    for (version, scope), group in sorted(groups.items()):
        items = [item for run in group for item in run['items']]
        metrics = {}
        for h in HORIZONS:
            all_points = [item['points'][h] for item in items]
            points = [p for p in all_points if p['status'] == 'observed']
            direction = Counter(p['direction'] for p in points)
            metrics[h] = dict(statusCounts=dict(Counter(p['status'] for p in all_points)),
                observed=len(points), up=direction['up'], flat=direction['flat'], down=direction['down'],
                upPct=round(100*direction['up']/len(points), 4) if points else None,
                meanPct=round(mean(p['changePct'] for p in points), 6) if points else None,
                dailyCloseOnly=sum(p['evidence'] == 'daily_close_only' for p in points))
        output.append(dict(version=version, scope=scope, rounds=len(group),
            emptyRounds=sum(not run['items'] for run in group), picks=len(items),
            references=dict(Counter(it['referenceStatus'] for it in items)), horizons=metrics))
    return output


def readonly(path):
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)
    db.execute('PRAGMA query_only=ON')
    db.execute('BEGIN')
    return closing(db)


def _write(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, prefix='.feedback-', suffix='.tmp') as stream:
        tmp = Path(stream.name)
        try:
            stream.write(json.dumps(report, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf8'))
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _publications(db, extra):
    yield from db.execute('SELECT run_id,version,document FROM publications ORDER BY as_of,run_id')
    seen = set()
    for entry in extra or ():
        run = entry.get('runId')
        if not (isinstance(run, str) and run.startswith('watch-') and entry.get('version') == 'timing-watch-v1'
                and entry.get('scanSlot') == 'watch' and entry.get('official') is False
                and entry.get('status') == 'published' and isinstance(entry.get('items'), list)):
            raise ValueError('extra must contain committed timing-watch-v1 publications only')
        if run in seen:
            raise ValueError('duplicate watch publication')
        seen.add(run)
        yield run, entry['version'], json.dumps(entry, ensure_ascii=False, sort_keys=True, allow_nan=False)


def update_publication_feedback(data_dir, as_of, report_dir, extra=None):
    """Update an independent report. Supply all committed local watch publications via extra."""
    now = stamp(as_of)
    if not now:
        raise ValueError('as_of requires a timezone')
    root, out = Path(data_dir), Path(report_dir) / FILENAME
    pub = root / 'published-picks-v1.sqlite3'
    minutes = root / 'minute_history/minute-bars-v2.sqlite3'
    if not pub.is_file() or not minutes.is_file():
        return dict(status='source_unavailable', publicationData=pub.is_file(), minuteData=minutes.is_file())
    old = {}
    if out.is_file():
        try:
            previous = json.loads(out.read_bytes())
            last = stamp(previous.get('asOf'))
            if last and last > now:
                return dict(status='newer_report_exists', asOf=last.isoformat())
            if previous.get('method') == METHOD and last and digest(previous['runs']) == previous['digest']:
                old = {r['runId']: r for r in previous['runs']}
        except (ValueError, TypeError, KeyError, AttributeError):
            old = {}
    runs, reused = [], 0
    with readonly(pub) as publications, readonly(minutes) as archive:
        for run, version, raw in _publications(publications, extra):
            doc = json.loads(raw)
            if doc.get('status') != 'published':
                continue
            if run != doc.get('runId') or version != doc.get('version'):
                raise ValueError('inconsistent publication identity')
            when = stamp(doc.get('publishedAt'))
            if (when or stamp(doc.get('asOf')) or now) > now:
                continue
            scope = 'official' if doc.get('official') is True else 'manual' if doc.get('official') is False else 'unknown'
            if version == 'timing-watch-v1' and doc.get('scanSlot') == 'watch':
                scope = 'watch'
            evidence, keys = [], []
            for item in doc['items']:
                row = None
                if reference(doc, item, when) in ('verified_recheck', 'verified_auction', 'verified_watch'):
                    row = archive.execute('''SELECT q.status,q.revision,q.updated_at,q.verification_json,s.payload
                        FROM sessions s LEFT JOIN session_quality q USING(code,day)
                        WHERE s.code=? AND s.day=?''', (item['code'], when.date().isoformat())).fetchone()
                evidence.append(row)
                keys.append([*row[:4], sha256(row[4] or b'').hexdigest()] if row else None)
            fingerprint = digest([METHOD, raw, keys])
            previous = old.get(run)
            if previous and previous.get('fingerprint') == fingerprint and not previous.get('retry'):
                runs.append(previous)
                reused += 1
                continue
            items = [observe(doc, item, now, row) for item, row in zip(doc['items'], evidence)]
            retry = any(p['status'] in ('pending','evidence_not_yet_known') for it in items for p in it['points'].values())
            runs.append(dict(runId=run, version=version, scope=scope, slot=doc.get('scanSlot'),
                             publishedAt=doc.get('publishedAt'), fingerprint=fingerprint, retry=retry, items=items))
    result = dict(schema=SCHEMA, method=METHOD, asOf=now.isoformat(), summary=summarize(runs),
                  rounds=len(runs), picks=sum(len(r['items']) for r in runs),
                  digest=digest(runs), executionVerified=False, trainingEligible=False)
    _write(out, dict(result, runs=runs))
    return dict(result, status='updated', reusedRounds=reused, refreshedRounds=len(runs)-reused, file=out.name)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--report-dir', type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument('--as-of', default=None)
    args = parser.parse_args()
    receipt = update_publication_feedback(args.data_dir, args.as_of or datetime.now(TZ), args.report_dir)
    print(json.dumps(receipt, ensure_ascii=False))
