"""Point-in-time market paths for channel rules, in completed-minute end time."""
from datetime import datetime, timedelta
from math import isfinite
import re
from time import monotonic

import requests

from src.services.software_market import SoftwareMarketClient
from .intraday_evidence import SHANGHAI, _datetime, _normalize, parse_tencent_intraday
from .minute_history import bar_session, bounded_fetch_map, normalize_bars, number
from .minute_integrity import identity_matches
from .strategy_channels import PARAMETERS


def _path(points, source):
    if not points:
        return {}
    return {'status': 'observed', 'source': source, 'sourceTime': points[-1]['sourceTime'],
            'amountKind': 'interval', 'amountUnit': 'CNY', 'volumeKind': 'interval',
            'volumeUnit': 'shares', 'points': points[-35:]}


def _has_activity(packet, points):
    return any(packet.get(key + 'Kind') == 'interval' and packet.get(key + 'Unit') == unit
               and all(isinstance(p.get(key), (float, int)) and isfinite(p[key]) and p[key] >= 0
                       for p in points[1:]) for key, unit in [('amount', 'CNY'), ('volume', 'shares')])


def archived_path(code, rows, cutoff):
    points, sources = [], set()
    for row in rows:
        end = _datetime(row['end'])
        if end.date() != cutoff.date() or end > cutoff or row.get('data_quality_status') == 'tainted':
            continue
        if row.get('data_quality_status') != 'verified' and not identity_matches(row, code):
            continue
        if row.get('corporate_action') or row.get('suspended') or row.get('no_price_limit'):
            continue
        points.append({'sourceTime': end.isoformat(), 'price': row['close'],
                       'amount': row.get('amount_cny'), 'volume': row.get('volume_shares')})
        sources.add(row.get('source') or '分钟归档')
    if not points:
        return {}
    last = _datetime(points[-1]['sourceTime'])
    boundary = cutoff
    if 690 <= cutoff.hour * 60 + cutoff.minute <= 780:
        boundary = cutoff.replace(hour=11, minute=30)
    elif cutoff.hour >= 15:
        boundary = cutoff.replace(hour=15, minute=0)
    if (boundary - last).total_seconds() > 120:
        return {}
    return {**_path(points, ' / '.join(sorted(sources))), 'code': code}


def prefer_strategy_path(archived, provider, cutoff, *, require_activity=False):
    """Select one evidenced path; never splice prices, units or sources."""
    cutoff = _datetime(cutoff)
    if archived and provider and archived.get('code') and provider.get('code') and archived['code'] != provider['code']:
        return {}
    if cutoff.weekday() >= 5 or (cutoff.hour, cutoff.minute) <= (9, 30):
        return {}
    afternoon = cutoff.hour >= 13
    boundary = min(cutoff, cutoff.replace(hour=15 if afternoon else 11, minute=0 if afternoon else 30,
                                         second=0, microsecond=0))
    session = bar_session(boundary)
    if not session:
        return {}
    options = []
    for packet in (archived, provider):
        if not packet or not packet.get('source') or packet.get('status', 'observed') != 'observed':
            continue
        try:
            points = []
            for point in packet.get('points') or []:
                end = _datetime(point['sourceTime'])
                price = float(point['price'])
                if (end.date() == cutoff.date() and bar_session(end) == session and end <= boundary
                        and isfinite(price) and price > 0):
                    if points and end <= points[-1][0]:
                        raise ValueError('duplicate or out of order')
                    if points and (end - points[-1][0]).total_seconds() > 120:
                        points.clear()
                    points.append((end, point))
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
        if not points or (boundary - points[-1][0]).total_seconds() > 120:
            continue
        points = points[-35:]
        eligible = (len(points) >= PARAMETERS['minimumPoints']
                    and (points[-1][0] - points[0][0]).total_seconds() >= PARAMETERS['minimumWindowSeconds'])
        activity = _has_activity(packet, [p for _, p in points])
        previous = packet.get('previousClose')
        verified_index_close = (packet.get('code') == '000300' and isinstance(previous, (int, float))
                                and isfinite(previous) and previous > 0)
        quality = (eligible, verified_index_close, require_activity and eligible and activity,
                   points[-1][0], activity, len(points))
        options.append((quality, {**packet, 'points': [p for _, p in points], 'sourceTime': points[-1][0].isoformat()}))
    return max(options, key=lambda item: item[0])[1] if options else {}


def provider_path(payload, symbol, cutoff):
    root = (payload.get('data') or {}).get(symbol) or {}
    qt = (root.get('qt') or {}).get(symbol) or []
    if len(qt) < 31 or qt[2] != symbol[2:]:
        return {}
    try:
        quote_time = datetime.strptime(qt[30], '%Y%m%d%H%M%S').replace(tzinfo=SHANGHAI)
        rows = parse_tencent_intraday(payload, symbol[2:], market_symbol=symbol)
    except (TypeError, ValueError):
        return {}
    if cutoff.date() != quote_time.date():
        return {}
    minute = timedelta(minutes=1)
    normalized, _ = _normalize(rows, min(cutoff, quote_time))
    points = []
    for start, row in sorted(normalized.items()):
        end = start + minute
        if start.date() != cutoff.date() or not bar_session(end):
            continue
        point = {'sourceTime': end.isoformat(), 'price': row['price']}
        prev = normalized.get(start - minute)
        if prev and bar_session(start) == bar_session(end):
            for field, key in [('amount', 'cumulative_amount_cny'), ('volume', 'cumulative_volume_shares')]:
                if row[key] is not None and prev[key] is not None and row[key] >= prev[key]:
                    point[field] = row[key] - prev[key]
        points.append(point)
    path = _path(points, '腾讯分时')
    if path:
        path.update(code=qt[2], name=qt[1], providerTime=quote_time.isoformat())
        try:
            previous = float(qt[4])
            if 0 < previous < float('inf'):
                path['previousClose'] = previous
        except (TypeError, ValueError):
            pass
    return path


def chart_path(packet, symbol, cutoff):
    """Read verified, completed bars from the same provider/cache as the chart."""
    code, market = symbol[2:], int(symbol.startswith('sh'))
    evidence = packet.get('identity_evidence') or {}
    source = packet.get('source')
    if (not source or packet.get('time_semantics') != 'bar_end' or packet.get('adjustment') != 'none'
            or evidence.get('status') != 'provider_reply_checked' or evidence.get('period') != '1'
            or any(evidence.get(key + '_code') != code or evidence.get(key + '_market') != market
                   for key in ('requested', 'response'))
            or (source == 'tdx-mac' and evidence.get('page_cursor_checked') is not True)):
        return {}
    is_index = symbol == 'sh000300'
    use_volume = not is_index and packet.get('volume_unit') == 'shares'
    use_amount = not is_index and packet.get('amount_unit') == 'CNY'
    rows = []
    for row in packet.get('bars') or []:
        if (row.get('identity_evidence', evidence) != evidence or row.get('source', source) != source
                or any(row.get(key) for key in ('corporate_action', 'suspended', 'no_price_limit'))):
            return {}
        # Index level is not a traded share price. Its turnover does not supply
        # an index price or the stock's interval volume.
        rows.append({**row, 'volume_shares': row.get('volume_shares') if use_volume else None,
                     'amount_cny': row.get('amount_cny') if use_amount else None})
    completed = normalize_bars(rows, min(cutoff, _datetime(packet['fetched_at'])))
    points = [{'sourceTime': end.isoformat(), 'price': row['close'],
               'amount': row['amount_cny'], 'volume': row['volume_shares']}
              for end, row in sorted(completed.items()) if end.date() == cutoff.date()]
    path = _path(points, '软件行情/' + source)
    if not path:
        return {}
    path['code'] = code
    if is_index:
        path['name'] = '沪深300'
        previous = number(packet.get('previous_close'))
        if (previous and previous > 0 and packet.get('previous_close_date') == cutoff.date().isoformat()
                and packet.get('previous_close_source')):
            path.update(previousClose=previous, previousCloseSource=packet['previous_close_source'],
                        previousCloseDate=packet['previous_close_date'])
            if packet.get('previous_close_quote_time'):
                path['previousCloseQuoteTime'] = packet['previous_close_quote_time']
    return prefer_strategy_path(path, {}, cutoff)


def strategy_path_ready(path, *, benchmark=False, require_activity=False):
    points = path.get('points', [])
    if len(points) < PARAMETERS['minimumPoints']:
        return False
    span = _datetime(points[-1]['sourceTime']) - _datetime(points[0]['sourceTime'])
    if span.total_seconds() < PARAMETERS['minimumWindowSeconds']:
        return False
    if benchmark:
        return bool(path.get('previousClose'))
    return not require_activity or _has_activity(path, points)


def fetch_strategy_paths(codes, board, cutoff, archived, deadline, *, peers_only=False, benchmark=True,
                         require_candidate_activity=True):
    """Cover the index and representative peers first, then missing candidate paths."""
    from itertools import zip_longest
    candidates = set(codes)
    themes = [theme for theme in board.get('peerGroups', board.get('themes', []))
              if candidates.intersection(theme.get('memberCodes') or [])]
    selected = set((board.get('selection') or {}).get('selectedIds', []))
    themes.sort(key=lambda theme: (not (theme.get('selected') or theme.get('id') in selected), str(theme.get('id'))))
    peers = [sorted(set(str(code) for code in theme.get('memberCodes', ()))) for theme in themes]
    # Interleave groups in stable membership order. Selection is independent of returns.
    first_peers = [code for group in zip_longest(*(members[:8] for members in peers))
                   for code in group if code]
    symbols = ['sh000300'] if benchmark else []
    ordered = first_peers if peers_only else (code for pair in zip_longest(codes, first_peers) for code in pair if code)
    for code in dict.fromkeys(ordered):
        if not re.fullmatch(r'(60|68|00|30)\d{4}', code) or code in archived:
            continue
        symbols.append(('sh' if code.startswith('6') else 'sz') + code)

    def fetch(symbol):
        remaining = deadline - monotonic()
        if remaining <= 0:
            return symbol, {}
        needs_activity = require_candidate_activity and symbol[2:] in candidates and symbol != 'sh000300'
        needs = {'benchmark': symbol == 'sh000300', 'require_activity': needs_activity}
        primary = {}
        try:
            client = SoftwareMarketClient.from_environment()
            if client.available:
                client.read_timeout = min(1.25, remaining / 2)
                qualified = symbol[2:] + '.' + symbol[:2].upper()
                primary = chart_path(client.bars(qualified, period='1', count=64), symbol, cutoff)
        except (requests.RequestException, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
            pass
        remaining = deadline - monotonic()
        if strategy_path_ready(primary, **needs) or remaining <= 0:
            return symbol, primary
        try:
            response = requests.get('https://web.ifzq.gtimg.cn/appstock/app/minute/query',
                                    params={'code': symbol}, timeout=min(2.5, remaining))
            response.raise_for_status()
            fallback = prefer_strategy_path({}, provider_path(response.json(), symbol, cutoff), cutoff)
        except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError):
            return symbol, primary
        if strategy_path_ready(fallback, **needs):
            return symbol, fallback
        return symbol, prefer_strategy_path(primary, fallback, cutoff, require_activity=needs_activity)

    results, _ = bounded_fetch_map(fetch, symbols, workers=8, timeout=max(0, deadline-monotonic()))
    series = dict(results)
    index_path = series.pop('sh000300', {}) or {'status': 'unavailable', 'code': '000300', 'name': '沪深300'}
    return {'cutoffAt': cutoff.isoformat(), 'benchmark': index_path,
            'providerPlanned': len(symbols) - int(benchmark), 'providerObserved': sum(bool(path) for path in series.values()),
            'stocks': {symbol[2:]: path for symbol, path in series.items() if path}}
