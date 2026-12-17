"""Read-only Tencent feeds for the local intraday recheck. No application imports."""
from datetime import datetime, timedelta, timezone
import json
from math import isfinite
import re
from time import monotonic

import requests

SH = timezone(timedelta(hours=8))
MINUTE = timedelta(minutes=1)
QUOTE_URL = 'https://qt.gtimg.cn/q='
MINUTE_URL = 'https://web.ifzq.gtimg.cn/appstock/app/minute/query'
FLOW_URL = 'https://proxy.finance.qq.com/cgi/cgi-bin/fundflow/hsfundtab'
_MAIN = re.compile(r'(?:000|001|002|003|600|601|603|605)[0-9]{3}')
_LINES = re.compile(r'v_((?:sh|sz)[0-9]{6})="([^"]*)"')
_BATCH = 120
_ERRORS = (requests.RequestException, OSError, ValueError, TypeError, KeyError, IndexError, OverflowError)


def _now():
    return datetime.now(SH)


def _symbol(code):
    return ('sh' if code.startswith('6') else 'sz') + code


def _session(t):
    if t.weekday() >= 5:
        return None
    m = t.hour * 60 + t.minute
    if 570 <= m < 690:
        return 'am'
    if 780 <= m < 897:
        return 'pm'
    return None


def _num(value):
    if isinstance(value, bool):
        raise ValueError('invalid number')
    result = float(value)
    if not isfinite(result):
        raise ValueError('non-finite number')
    return result


def _request(url, params=None):
    """No redirects, environment proxy, saved credentials, persistent cookies or browser."""
    deadline = monotonic() + 5
    headers = {'User-Agent': 'StockKingPublicQuotes/1.0', 'Referer': 'https://gu.qq.com/',
               'Cache-Control': 'no-cache'}
    with requests.Session() as session:
        session.trust_env = False
        with session.get(url, params=params, headers=headers, timeout=(2.3, 3.0),
                         stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                raise ValueError('quote source unavailable')
            body = bytearray()
            for chunk in response.iter_content(16384):
                if monotonic() > deadline or len(body) + len(chunk) > 1024 * 1024:
                    raise ValueError('response too slow or large')
                body.extend(chunk)
            return bytes(body)


def _stamp(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{14}', value):
        raise ValueError('missing provider time')
    return datetime.strptime(value, '%Y%m%d%H%M%S').replace(tzinfo=SH)


def _fresh(stamp, now):
    return (stamp.date() == now.date() and _session(stamp) is not None and
            _session(stamp) == _session(now) and 0 <= (now - stamp).total_seconds() <= 30)


def _quote(code, fields, now):
    name, stamp = fields[1].strip(), _stamp(fields[30])
    if fields[2] != code or not name or not _fresh(stamp, now):
        return None
    price, prev, opened, high, low, upper, lower = (
        _num(fields[i]) for i in (3, 4, 5, 33, 34, 47, 48))
    bid, bid_lots, ask, ask_lots = (_num(fields[i]) for i in (9, 10, 19, 20))
    if not (0 < lower < prev < upper and lower <= low <= price <= high <= upper
            and low <= opened <= high and lower <= bid < ask <= upper
            and bid_lots > 0 and ask_lots > 0 and bid_lots.is_integer() and ask_lots.is_integer()):
        return None
    # The compound field reports actual yuan. The standalone amount is rounded to 万元.
    # Verify both against each other and convert Tencent lots to shares exactly once.
    last, lots, amount = map(_num, fields[35].split('/'))
    if not (last == price and lots == _num(fields[36]) == _num(fields[6])
            and 0 < lots and lots.is_integer() and amount > 0
            and abs(amount - 10000 * _num(fields[37])) <= 10000):
        return None
    volume = int(lots) * 100
    if not low - .01 <= amount / volume <= high + .01:
        return None
    return dict(code=code, name=name, price=price, pre_close=prev, open_price=opened,
                high=high, low=low, amount=amount, volume=volume, limit_up=upper, limit_down=lower,
                source_time=stamp.isoformat(), source='tencent', bid1=bid, ask1=ask,
                ask_size=int(ask_lots) * 100)


def _parse_quotes(payload, requested, now):
    result, seen = {}, set()
    for symbol, body in _LINES.findall(payload):
        code = symbol[2:]
        if code not in requested or symbol != _symbol(code):
            continue
        if code in seen:
            result.pop(code, None)
            continue
        seen.add(code)
        try:
            item = _quote(code, body.split('~'), now)
            if item:
                result[code] = item
        except _ERRORS:
            continue
    return result


def fetch_quotes(codes, *, include_held=False):
    """Return fresh, two-sided Shanghai/Shenzhen main-board snapshots keyed by code."""
    if not _session(_now()):
        return {}
    if isinstance(codes, str):
        codes = [codes]
    pattern = re.compile(r'(?:000|001|002|003|300|301|302|600|601|603|605|688|689)[0-9]{3}') if include_held else _MAIN
    wanted = list(dict.fromkeys(c for c in codes if isinstance(c, str) and pattern.fullmatch(c)))
    result = {}
    for start in range(0, len(wanted), _BATCH):
        group = wanted[start:start + _BATCH]
        try:
            body = _request(QUOTE_URL + ','.join(map(_symbol, group)))
            result.update(_parse_quotes(body.decode('gb18030'), set(group), _now()))
        except _ERRORS:
            continue
    now = _now()
    return {code: row for code, row in result.items() if _fresh(datetime.fromisoformat(row['source_time']), now)}


def _insert(rows, stamp, value):
    if stamp in rows and rows[stamp] != value:
        rows[stamp] = None  # Conflicting snapshots invalidate their minute.
    else:
        rows[stamp] = value


def _minutes(payload, symbol, now):
    if not isinstance(payload, dict) or payload.get('code') not in (0, '0'):
        raise ValueError('minute source unavailable')
    packet = payload['data'][symbol]
    sessions = packet['data']
    if isinstance(sessions, dict):
        sessions = [sessions]
    latest = now.replace(second=0, microsecond=0)
    if 'qt' in packet:
        embedded = packet['qt'][symbol]
        update = _stamp(embedded[30])
        if embedded[2] != symbol[2:] or update.date() != now.date() or _session(update) != _session(now):
            raise ValueError('minute identity or session mismatch')
        latest = min(latest, update.replace(second=0, microsecond=0))
    rows, marker = {}, None
    day = now.strftime('%Y%m%d')
    for session in sessions:
        if not isinstance(session, dict) or str(session.get('date')) != day:
            continue
        for raw in session['data']:
            try:
                fields = raw.split() if isinstance(raw, str) else []
                if len(fields) < 2 or not re.fullmatch('[0-9]{4}', fields[0]):
                    continue
                end = datetime.strptime(day + fields[0], '%Y%m%d%H%M').replace(tzinfo=SH)
                # minute/query labels the closing boundary. 09:30 is the auction point.
                # A next-minute label confirms completion but never contributes its price.
                if _session(end - MINUTE) != _session(now) or end > latest + MINUTE:
                    continue
                marker = end if marker is None else max(marker, end)
                if end > latest:
                    continue
                price = _num(fields[1])
                if price > 0:
                    _insert(rows, end, price)
            except (ValueError, TypeError, OverflowError):
                continue
    if not rows:
        return [], None
    end = marker - MINUTE
    if end > now or (now - end).total_seconds() >= 120:
        return [], None
    prices, at = [], end
    while rows.get(at) is not None:
        prices.append(rows[at])
        at -= MINUTE
    if len(prices) < 6:
        return [], None
    return prices[::-1], end


def _flows(payload, symbol, end, now):
    if not isinstance(payload, dict) or payload.get('code') not in (0, '0'):
        raise ValueError('flow source unavailable')
    data = payload['data']
    trend, current = data['todayFundTrend'], data.get('todayFundFlow')
    if not isinstance(trend, dict) or trend.get('stockCode') != symbol or not isinstance(trend.get('minList'), list):
        raise ValueError('fund identity mismatch')
    if current is not None and (not isinstance(current, dict) or current.get('stockCode') != symbol):
        raise ValueError('current fund identity mismatch')
    fields = ('MainNetInflow', 'SmallNetInflow', 'NormalNetInflow', 'BigNetInflow',
              'SuperNetInflow', 'MainInflow', 'MainOutflow')
    rows, advanced = {}, False
    for row in trend['minList']:
        if not isinstance(row, dict):
            continue
        try:
            raw = str(row['time'])
            if not re.fullmatch('[0-9]{12}', raw):
                continue
            start = datetime.strptime(raw, '%Y%m%d%H%M').replace(tzinfo=SH)
            if start.date() != now.date() or start > now or _session(start) != _session(now):
                continue
            # hsfundtab labels starts. Never count an in-progress cumulative value.
            at = start + MINUTE
            if at > end:
                advanced = True
                continue
            main, small, normal, big, large, incoming, outgoing = (_num(row[key]) for key in fields)
            if (min(incoming, outgoing) < 0 or abs(main - big - large) > 2
                    or abs(main - incoming + outgoing) > 2 or abs(main + small + normal) > 2):
                continue
            _insert(rows, at, (main, incoming, outgoing))
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
    values = {}
    for n in (3, 5, 15):
        series = [rows.get(end - i * MINUTE) for i in range(n, -1, -1)]
        if not advanced or not all(series):
            continue
        if any(a[1] > b[1] or a[2] > b[2] for a, b in zip(series, series[1:])):
            continue
        values[f'flow{n}'] = series[-1][0] - series[0][0]
    return values


def fetch_detail(code, now):
    """Continuous completed prices plus aligned Tencent estimated large-order net flows (CNY)."""
    result = dict(prices=[], bar_time=None, flow3=None, flow5=None, flow15=None, flow_time=None,
                  source='tencent', flow_basis='estimated_net_large_plus_super_large_cny')
    if not isinstance(code, str) or not _MAIN.fullmatch(code) or not isinstance(now, datetime):
        return result
    now = now.astimezone(SH) if now.tzinfo else now.replace(tzinfo=SH)
    if not _session(now):
        return result
    symbol = _symbol(code)
    try:
        prices, end = _minutes(json.loads(_request(MINUTE_URL, {'code': symbol})), symbol, now)
        if not prices:
            return result
        result.update(prices=prices, bar_time=end.isoformat())
        payload = json.loads(_request(FLOW_URL, {'code': symbol, 'type': 'todayFundTrend,todayFundFlow'}))
        values = _flows(payload, symbol, end, now)
        if values:
            result.update(values, flow_time=end.isoformat())
    except _ERRORS:
        pass
    return result
