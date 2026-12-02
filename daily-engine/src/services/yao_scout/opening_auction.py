"""Rank observed opening prints while the exchange is between auction and continuous trading."""
from collections import Counter, defaultdict
from bisect import bisect_left
from datetime import datetime, time
from math import isfinite
from statistics import median
import re

from .daily_opportunities import TZ
from .premarket import _event_risks, previous_session
from .research_factors import event_factor

RULE = {'id': 'opening_auction', 'name': '集合竞价精选', 'version': '1'}
POLICY = '在已核验的研究样本中，竞价高开并领先参照组，竞价成交额或竞价额占昨全天比例达到可比样本中位数。按超额涨幅和成交活跃度等权排序，同分优先已核验事件。'


def _stamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(TZ) if parsed.tzinfo else None
    except (ValueError, TypeError, OverflowError):
        return None


def valid_print(row, code, now):
    if not isinstance(row, dict) or row.get('kind') != 'opening_print' or row.get('code') != code:
        return False
    source, available = _stamp(row.get('sourceTime')), _stamp(row.get('availableAt'))
    local = now.astimezone(TZ)
    values = [row.get(key) for key in ('price', 'previousClose', 'amountCny', 'volumeShares')]
    return bool(source and available and row.get('source') in ('tencent', 'sina')
                and source.date() == local.date() and source <= available <= local
                and time(9,25) <= source.time() <= local.time() < time(9,30)
                and all(isinstance(v, (int, float)) and isfinite(v) and v > 0 for v in values))


def _previous_amount(baseline, session, previous_price):
    if (baseline.get('asOf') != session or not baseline.get('source')
            or (baseline.get('liquidityEvidence') or {}).get('amountUnit') != 'CNY'):
        return None
    metrics = baseline.get('metrics') or {}
    close, amount = metrics.get('last_close'), metrics.get('last_amount')
    if not all(isinstance(v,(float,int)) and isfinite(v) and v > 0 for v in (close, amount)):
        return None
    return amount if abs(close-previous_price) <= .011 else None


def build_auction(queued, quotes, contexts, decision, top_n, daily=None):
    eligible, sector_members, excluded = [], defaultdict(list), Counter()
    previous = previous_session(decision).isoformat() if daily else None
    for item in queued:
        code, name = item['code'], item.get('name') or item['code']
        quote = quotes.get(code) or {}
        row = quote.get('opening_print')
        if not valid_print(row, code, decision):
            excluded['竞价成交价、量额或源时点未核实'] += 1
            continue
        if (not re.fullmatch(r'(?:000|001|002|003|600|601|603|605)\d{3}', code)
                or re.search(r'ST|退|整理|停牌', name+' '+row.get('name', ''), re.I)
                or any(quote.get(key) is True for key in ('suspended','corporate_action','no_price_limit'))):
            excluded['交易状态或证券范围不符'] += 1
            continue
        if row.get('limitUp') and row['price'] >= row['limitUp']-.005:
            excluded['竞价已到涨停，仅观察'] += 1
            continue
        if _event_risks(contexts.get(code) or {}, decision)[1]:
            excluded['已披露的业绩或解禁风险'] += 1
            continue
        sector = str(item.get('industry') or '').strip()
        if sector.lower() in {'nan', 'none', '未知', '--'}:
            sector = ''
        change = (row['price']/row['previousClose']-1)*100
        entry = {'code': code, 'name': name, 'print': row, 'sector': sector, 'gap': change}
        baseline = (daily or {}).get(code) or {}
        prior = _previous_amount(baseline, previous, row['previousClose']) if baseline else None
        entry['priorAmountPct'] = 100*row['amountCny']/prior if prior else None
        entry['priorAmountSource'] = baseline.get('source') if prior else None
        eligible.append(entry)
        if sector:
            sector_members[sector].append(entry)
    amounts = sorted(x['print']['amountCny'] for x in eligible)
    gaps = sorted(x['gap'] for x in eligible)
    ratios = sorted(x['priorAmountPct'] for x in eligible if x['priorAmountPct'] is not None)
    candidates = []
    for x in eligible:
        if x['print'].get('limitUp') is None:
            # Still a real opening print for the peer comparison. It cannot
            # become a recommendation until the daily ceiling is evidenced.
            excluded['当日涨停价来源未核实'] += 1
            continue
        peers = [p for p in sector_members.get(x['sector'], []) if p is not x]
        sector_known = len(peers) >= 2
        peer_gaps = [p['gap'] for p in peers] if sector_known else gaps.copy()
        if not sector_known:
            peer_gaps.remove(x['gap'])
        if len(peer_gaps) < 2:
            excluded['可比竞价样本不足'] += 1
            continue
        ref = median(peer_gaps)
        amount = x['print']['amountCny']
        ratio = x['priorAmountPct']
        relative_activity = (ratio is not None and len(ratios) >= 3 and ratio >= median(ratios))
        if x['gap'] <= max(0, ref) or (amount < median(amounts) and not relative_activity):
            excluded['竞价涨幅或成交额未领先'] += 1
            continue
        absolute_rank = bisect_left(amounts, amount)/len(amounts)
        own_rank = bisect_left(ratios, ratio)/len(ratios) if ratio is not None and len(ratios) >= 3 else 0
        x.update(activityRank=max(absolute_rank, own_rank), peerMedian=ref, peerCount=len(peer_gaps), comparison=x['sector']+'同行' if sector_known else '竞价研究样本',
                 relativeGap=x['gap']-ref)
        candidates.append(x)
    differences = sorted(x['relativeGap'] for x in candidates)
    for x in candidates:
        context = contexts.get(x['code']) or {}
        disclosures = event_factor(context, decision).get('disclosureEvidence', []) if context.get('disclosures') else []
        events = sorted((e for e in disclosures if e.get('positiveCatalyst') or e.get('researchCandidate')),
                        key=lambda e: e.get('publishedAt') or e.get('publishedDate') or '', reverse=True)
        x['event'] = events[0] if events else None
        x['score'] = (bisect_left(differences, x['relativeGap'])/len(differences)
                      + x['activityRank'])/2
    candidates.sort(key=lambda x: (-x['score'], (x['event'] or {}).get('publishedAt') is None
                                    and (x['event'] or {}).get('publishedDate') is None, x['code']))
    items = []
    for rank, x in enumerate(candidates[:max(0,min(5,int(top_n)))], 1):
        row, event = x['print'], x['event']
        reasons = [f"竞价成交{x['print']['amountCny']/10000:,.0f}万元，核验样本中位数{median(amounts)/10000:,.0f}万元。",
                   f"竞价高开{x['gap']:.2f}%，{x['comparison']}{x['peerCount']}只的中位涨幅{x['peerMedian']:+.2f}%，领先{x['relativeGap']:.2f}个百分点。"]
        if x['priorAmountPct'] is not None:
            reasons.append(f"本次竞价成交额占上一交易日全天成交额{x['priorAmountPct']:.2f}%。")
        if event:
            reasons.append(f"{event.get('publishedAt') or event.get('publishedDate')} 披露《{event['title']}》，来源{event['source']}。")
        evidence = {**row, 'peerCount': x['peerCount'], 'peerGroup': x['comparison'], 'peerMedianGapPct': x['peerMedian'],
                    'amountMedianCny': median(amounts), 'sampleSize': len(eligible), 'priorAmountPct': x['priorAmountPct'],
                    'priorAmountSession': previous if x['priorAmountPct'] is not None else None,
                    'priorAmountSource': x['priorAmountSource'], 'catalyst': event}
        items.append({'rank': rank, 'code': x['code'], 'name': x['name'], 'price': row['price'], 'basisLabel': '竞价成交价',
                      'source': row['source'], 'sourceTime': row['sourceTime'], 'availableAt': row['availableAt'],
                      'sourceUrl': row.get('sourceUrl'), 'openingGapPct': round(x['gap'],3),
                      'risk': '开盘后能否按此价买入须重新核验，竞价成交额不能区分主动流入流出。',
                      'status': 'auction_selected', 'entryEligible': False, 'executable': False,
                      'auctionEvidence': evidence, 'reasons': reasons, 'selectionReasons': list(reasons),
                      'strategyMatches': [{**RULE, 'rank': rank, 'score': round(x['score'],5), 'reasons': reasons}]})
    assessment = {'version': RULE['version'], 'decisionAt': decision.isoformat(), 'researchedCount': len(queued),
                  'validatedPrintCount': sum(valid_print((quotes.get(row['code']) or {}).get('opening_print'), row['code'], decision)
                                              for row in queued), 'comparableCount': len(eligible),
                  'qualifiedCount': len(candidates), 'excludedCounts': dict(excluded)}
    return items, assessment


def auction_publication(run):
    report = run['auctionAssessment']
    items = run['auctionCandidates']
    counts = report['excludedCounts']
    diagnostics = {**report, 'candidateCount': report['researchedCount'], 'matchedCount': report['qualifiedCount'],
                   'missingEvidenceCount': report['researchedCount'] - report['validatedPrintCount']}
    channel = {**RULE, 'count': len(items), 'matchedCount': report['qualifiedCount'],
               'reason': '' if items else max(counts, key=counts.get) if counts else '本轮无可比竞价样本',
               'exclusions': counts, 'diagnostics': diagnostics}
    return {'version': 'opening-auction-v1', 'strategyId': 'all', 'strategyName': '全部策略',
            'strategyVersion': 'opening-auction-v1', 'sourceRunId': run['run_id'], 'sourceTime': run['generatedAt'],
            'publishedAt': run['generatedAt'], 'items': items, 'channels': [channel],
            'ruleSnapshots': [{**RULE, 'description': POLICY}], 'selectionPolicy': POLICY,
            'validationStatus': 'unvalidated_rules'}


def displayable_auction(run):
    report = run.get('auctionAssessment') or {}
    selection = run.get('strategySelection') or {}
    decision, generated = _stamp(report.get('decisionAt')), _stamp(run.get('generatedAt'))
    items = selection.get('items')
    return bool(decision and generated and decision <= generated and decision.date() == generated.date()
                and time(9,25) <= decision.time() <= generated.time() < time(9,30)
                and report.get('version') == RULE['version'] and report.get('researchedCount', 0) > 0
                and selection.get('sourceRunId') == run.get('run_id') and selection.get('sourceTime') == run.get('generatedAt')
                and isinstance(items, list) and len(items) <= 5 and items == run.get('auctionCandidates')
                and all(valid_print(i.get('auctionEvidence'), i.get('code'), decision) for i in items))
