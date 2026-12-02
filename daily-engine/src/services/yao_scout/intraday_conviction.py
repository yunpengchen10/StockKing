"""Combine independent, timestamped observations for the intraday flow/heat channel."""
from datetime import date, timedelta

from .next_day_watch import number, timestamp


def _fresh(value, now, seconds=180):
    stamp = timestamp(value)
    return stamp if stamp and stamp.date() == now.date() and 0 <= (now-stamp).total_seconds() <= seconds else None


def _evidence(group, points, label, detail, source, at):
    return {'group': group, 'points': points, 'label': label, 'value': detail,
            'source': source, 'sourceTime': at.isoformat()}


def _minute(row, field, group, now):
    packet = row.get(field) or {}
    avail = (row.get('factorAvailability') or {}).get(group) or {}
    at = _fresh(packet.get('asOf'), now)
    if (at and packet.get('source') and avail.get('available') is True
            and timestamp(avail.get('sourceAsOf')) == at == timestamp(avail.get('stockAsOf'))):
        return packet, at
    return {}, None


def flow_observations(row, now):
    out = []
    fund, at = _minute(row, 'fundEvidence', 'F', now)
    delta = number((fund.get('metrics') or {}).get('main_net_flow_3m'))
    if delta is not None and delta != 0:
        out.append(_evidence('stockFlow', 3 if delta > 0 else -3, '个股近3分钟大单资金',
            f'供应商估算净额{delta/10000:+,.0f}万元', fund['source'], at))
    snapshot = ((row.get('discoveryEvidence') or {}).get('fundFlowDiscovery') or {})
    stamp = _fresh(snapshot.get('sourceTime'), now)
    known = timestamp(snapshot.get('evaluatedAt'))
    if (snapshot.get('code') == row.get('code') and snapshot.get('source') and stamp and known
            and stamp <= known <= now and snapshot.get('status') == 'observed'):
        stock = snapshot.get('stock') or {}
        net, amount = number(stock.get('mainNetFlowCny')), number(stock.get('amountCny'))
        if not out and net and amount and amount > 0 and abs(net) <= amount:
            out.append(_evidence('stockFlow', (2 if net > 0 else -2) + net/amount, '个股当日累计大单资金',
                f'供应商估算净额{net/10000:+,.0f}万元，占成交额{100*net/amount:+.1f}%',
                snapshot['source'], stamp))
        sector = snapshot.get('sector') or {}
        times = sector.get('sourceTimeRange') or []
        stamps = [_fresh(t, now) for t in times]
        net = number(sector.get('mainNetFlowCny'))
        if (sector.get('source') == snapshot['source'] and sector.get('name') and sector.get('excludedSelf') is True
                and sector.get('membershipComplete') is True and (number(sector.get('coveragePct')) or 0) >= 80
                and (number(sector.get('observedCount')) or 0) >= 3 and net
                and len(stamps) == 2 and all(stamps) and stamps[0] <= stamps[1] <= known):
            out.append(_evidence('sectorFlow', 2 if net > 0 else -2, '行业当日累计大单资金',
                f'{sector["name"]}剔除本股后合计估算净额{net/1e8:+.2f}亿元，覆盖{sector["observedCount"]}只',
                sector['source'], stamps[1]))
    return out


def relative_observations(row, run, now):
    out = []
    sector, at = _minute(row, 'sectorEvidence', 'S', now)
    metrics = sector.get('metrics') or {}
    rel, breadth = number(metrics.get('sector_relative_5m_pct')), number(metrics.get('sector_breadth'))
    if (rel is not None and breadth is not None and (number(metrics.get('sector_peer_count')) or 0) >= 3
            and (number(metrics.get('sector_coverage_pct')) or 0) >= 80):
        name = (sector.get('sector') or {}).get('name') or '同行'
        out.append(_evidence('sectorStrength', 2 if rel > 0 and breadth >= 50 else -1 if rel < 0 else 0,
            '相对行业', f'近5分钟相对{name}{rel:+.2f}个百分点，同行上涨占比{breadth:.0f}%', sector['source'], at))
    theme = row.get('themeEvidence') or {}
    at = _fresh(theme.get('sourceTime'), now)
    known = timestamp(theme.get('boardAsOf'))
    rank, breadth = number(theme.get('rank')), number(theme.get('breadthPct'))
    if (theme.get('selected') is True and theme.get('membershipEligible') is True and theme.get('marketEligible') is True
            and theme.get('status') == 'observed' and theme.get('source') and theme.get('name') and rank and breadth is not None
            and at and known and at <= known <= now and (theme.get('coverage') or {}).get('complete') is True):
        out.append(_evidence('themeHeat', 1 if breadth >= 50 else 0, '题材热度',
            f'{theme["name"]}热度排第{rank:.0f}，成分上涨占比{breadth:.0f}%', theme['source'], at))
    hot = (run.get('marketHeatEvidence') or {}).get(row['code']) or {}
    at, known = _fresh(hot.get('sourceTime'), now), timestamp(hot.get('observedAt'))
    ret, volume, rel = (number(hot.get(k)) for k in ('returnPercentile', 'amountPercentile', 'relativeToMarketPct'))
    if (at and known and at <= known <= now and hot.get('source') and (number(hot.get('comparisonCount')) or 0) >= 2
            and rel is not None and rel > 0 and all(v is not None and 50 < v <= 100 for v in (ret, volume))):
        out.append(_evidence('stockHeat', 2 + min(ret, volume)/100, '个股市场热度',
            f'{hot["comparisonCount"]}只同批股票中涨幅在{ret:.0f}分位、成交额在{volume:.0f}分位，较样本中位多涨{rel:.2f}个百分点',
            hot['source'], at))
    return out


def _events(row, run, now):
    discovery = (row.get('discoveryEvidence') or {}).get('evidence') or {}
    events = (discovery.get('catalyst') or {}).get('disclosureEvidence') or []
    relevant = []
    for event in events:
        stamp = timestamp(event.get('publishedAt'))
        known = timestamp(event.get('availableAt') or event.get('firstSeenAt'))
        publication_day = stamp.date() if stamp else None
        if stamp is None and event.get('availabilityBasis') == 'observed_public_listing_date_only' and known:
            try:
                publication_day = date.fromisoformat(str(event.get('publishedDate')))
            except ValueError:
                continue
            if publication_day <= known.date():
                stamp = known
        if not (event.get('code') == row['code'] and not event.get('disclosedRiskTerms')
                and event.get('source') and event.get('title') and stamp and known and stamp <= known <= now):
            continue
        try:
            scheduled = date.fromisoformat(str(event.get('eventDate')))
        except ValueError:
            scheduled = None
        upcoming = scheduled and 0 <= (scheduled-now.date()).days <= 14 and event.get('eventDateBasis') == 'explicit_announcement_title'
        if upcoming and event.get('researchCandidate') and event.get('positiveCatalyst') is not True:
            relevant.append(_evidence('event', 1, '已公告日程',
                f'{scheduled.isoformat()}，{event["title"]}。仅确认日程，结果待披露', event['source'], known))
            continue
        if event.get('positiveCatalyst') is not True:
            if event.get('researchCandidate') and event.get('evidenceScope') == 'title_only' and (now.date()-publication_day).days <= 3:
                relevant.append(_evidence('event', 0, '已观察到关联公告',
                    f'《{event["title"]}》，仅有公告标题，影响未核实', event['source'], known))
            continue
        if (now.date()-publication_day).days > 3 and not upcoming:
            continue
        detail = f'公司公告《{event["title"]}》'
        if upcoming:
            detail += f'，已公告安排日期为{scheduled.isoformat()}'
        relevant.append(_evidence('event', 3, '个股事件催化', detail, event['source'], stamp))
    brief = run.get('marketBrief') or {}
    known = timestamp(brief.get('asOf'))
    for theme in brief.get('mainlines') or []:
        stamp = timestamp(theme.get('eventSourceTime'))
        if (row['code'] in (theme.get('leaders') or []) and theme.get('name') and theme.get('source')
                and theme.get('catalyst') and stamp and known and stamp <= known <= now and (now-stamp).total_seconds() <= 3*86400):
            relevant.append(_evidence('event', 2, '题材事件催化',
                f'{theme["name"]}关联名单含本股。{theme["catalyst"]}', theme['source'], stamp))
    return max(relevant, key=lambda item: (item['points'], item['sourceTime'])) if relevant else None


def _unlock(row, now):
    context = (row.get('precisionDecision') or {}).get('sourceContext') or {}
    if context.get('code') != row.get('code') or not _fresh(context.get('decisionAt'), now, 21600):
        return None
    items = []
    for event in context.get('unlocks') or []:
        dates = [timestamp(event.get(k)) for k in ('firstSeenAt', 'availableAt', 'observedAt')]
        if not (all(dates) and dates[0] <= dates[1] <= dates[2] <= now and event.get('source')):
            continue
        try:
            unlock = date.fromisoformat(str(event.get('eventDate')))
        except ValueError:
            continue
        pct = number(event.get('floatRatioPct'))
        if pct is not None and pct > 0 and 0 <= (unlock - now.date()).days <= 14:
            items.append((unlock, _evidence('scheduledRisk', -1, '已知解禁日程',
                f'{unlock.isoformat()}有占比{pct:.2f}%的解禁安排，供给压力待跟踪', event['source'], dates[1])))
    return min(items, key=lambda pair: pair[0])[1] if items else None


def index_strength(stock_path, index_path, index_packet, stock_packet, now):
    """Relative five-minute change using exact common completed-minute anchors."""
    if not stock_path or not index_path:
        return None
    index = dict(index_path)
    price = dict(stock_path)
    end = min(stock_path[-1][0], index_path[-1][0])
    start = end - timedelta(minutes=5)
    if (not _fresh(end, now) or any(t not in index or t not in price for t in (start, end))
            or not index_packet.get('source') or not stock_packet.get('source')):
        return None
    relative = 100 * (price[end]/price[start] - index[end]/index[start])
    return _evidence('indexStrength', 1 if relative > 0 else -1 if relative < 0 else 0, '相对大盘',
        f'同一5分钟窗口较沪深300{relative:+.2f}个百分点',
        f'{stock_packet["source"]} / {index_packet["source"]}', end)


def evaluate(row, run, now, base, benchmark=None):
    evidence = flow_observations(row, now) + relative_observations(row, run, now)
    event = _events(row, run, now)
    if event:
        evidence.append(event)
    risk = _unlock(row, now)
    if risk:
        evidence.append(risk)
    if benchmark:
        evidence.append(benchmark)
    evidence.sort(key=lambda packet: (-abs(packet['points']), packet['group']))
    signals = {p['group'] for p in evidence if p['points'] > 0}
    score = sum(p['points'] for p in evidence)
    # Require an individual driver in addition to independent corroboration.
    eligible = bool(signals & {'stockFlow', 'stockHeat', 'event'} and len(signals) >= 2 and score >= 3)
    reasons = [f'{p["sourceTime"][5:16].replace("T"," ")} {p["label"]}：{p["value"]}（{p["source"]}）' for p in evidence]
    result = {'features': {**(base or {}), 'score': score}, 'reasons': reasons, 'evidence': evidence}
    return result, eligible


def watch_item(row, run, now, entry):
    """Allow one-sided limit books only in the non-executable observation list."""
    from .limit_entry import assess_limit_entry
    entry = entry or assess_limit_entry(row['code'], row.get('quote'), now)
    touched = entry['status'] in ('at_limit', 'touched_limit')
    if not (touched or entry.get('eligible')):
        return None
    result, _ = evaluate(row, run, now, None)
    heat = any(p['group'] == 'stockHeat' for p in result['evidence'])
    if not touched and not heat:
        return None
    quote = row.get('quote') or {}
    amount = number(quote.get('amount_cny', quote.get('amount')))
    if not amount or amount <= 0:
        return None
    reasons = result['reasons']
    if touched:
        reasons = [f'{entry["sourceTime"][11:19]} {entry["reason"]}，累计成交{amount/1e8:.2f}亿元（{entry["source"]}）', *reasons]
    packet = (run.get('marketHeatEvidence') or {}).get(row['code']) or {}
    heat_percentile = min(number(packet.get(key)) or 0 for key in ('amountPercentile', 'returnPercentile')) if heat else 0.
    return (int(heat), heat_percentile, result['features']['score'], amount), {
        'code': row['code'], 'name': row.get('name') or row['code'], 'price': entry['price'],
        'sourceTime': entry['sourceTime'], 'source': entry['source'], 'reasons': reasons,
        'risk': entry['reason'] if touched else '热度观察，正式推荐条件未满足'}
