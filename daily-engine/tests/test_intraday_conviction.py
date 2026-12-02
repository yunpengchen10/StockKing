from datetime import datetime

from src.services.akshare_context import for_stock
from src.services.stock_king_display import displayable_run
from src.services.stock_king_publications import PicksPublications
from src.services.yao_scout import intraday_conviction as signals
from src.services.yao_scout.research_factors import event_factor
from src.services.yao_scout.strategy_channels import build_strategy_publication
from tests.test_strategy_channels import candidate, run_for, STAMP


def heat(code, stamp=STAMP):
    return {code: {'comparisonCount': 3070, 'amountPercentile': 98, 'returnPercentile': 99,
        'relativeToMarketPct': 6, 'source': '市场快照', 'sourceTime': stamp, 'observedAt': stamp}}


def test_explicit_scheduled_title_through_company_context_and_frozen_ranking():
    row = candidate('600001')
    run = run_for([row])
    now = datetime.fromisoformat(run['generatedAt'])
    title = '关于公司将于2026年11月23日召开业绩说明会的公告'
    table = {'kind': 'disclosures', 'status': 'available', 'source': '公告列表', 'observedAt': STAMP,
        'rows': [{'股票代码': row['code'], '公告标识': 'A1', '公告日期': '2026-11-15', '公告标题': title,
                  '公告链接': 'https://example.com/A1'}]}
    ctx = for_stock({'tables': [table]}, row['code'], now)
    event = event_factor(ctx, now, calendar_provider=lambda start, end: [end])
    item, = event['disclosureEvidence']
    assert item['eventDate'] == '2026-11-23' and item['positiveCatalyst'] is False
    row['discoveryEvidence'] = {'evidence': {'catalyst': event}}
    run['marketHeatEvidence'] = heat(row['code'])
    pick, = build_strategy_publication(run)['items']
    assert '已公告日程' in ' '.join(pick['reasons']) and '结果待披露' in ' '.join(pick['reasons'])
    item['availableAt'] = '2026-11-19T10:32:00+08:00'
    late = build_strategy_publication(run)
    assert not late['items'] and late['heatWatch'][0]['code'] == row['code']
    run['marketHeatEvidence'] = heat(row['code'], '2026-11-19T10:20:00+08:00')
    assert not build_strategy_publication(run)['heatWatch']


def test_net_flow_and_sector_coverage_affect_ranking_then_fail_closed():
    row = candidate('600001')
    run = run_for([row])
    run['marketHeatEvidence'] = heat(row['code'])
    discovery = {'code': row['code'], 'status': 'observed', 'source': '资金估算',
        'sourceTime': STAMP, 'evaluatedAt': STAMP, 'stock': {'mainNetFlowCny': 200, 'amountCny': 1000},
        'sector': {'name': '通信', 'membershipComplete': True, 'excludedSelf': True,
            'sourceTimeRange': [STAMP, STAMP], 'source': '资金估算', 'coveragePct': 83,
            'observedCount': 5, 'mainNetFlowCny': 7000000}}
    row['discoveryEvidence'] = {'fundFlowDiscovery': discovery}
    pick, = build_strategy_publication(run, 'flow_heat')['items']
    assert {'stockHeat', 'sectorFlow', 'stockFlow'} == {p['group'] for p in pick['strategyMatches'][0]['evidence']}
    discovery['sector']['coveragePct'] = 30
    discovery['stock']['mainNetFlowCny'] = -200
    assert not build_strategy_publication(run, 'flow_heat')['items']


def test_all_touched_heat_stocks_are_individual_observations_and_persist(tmp_path):
    rows = [candidate(f'6000{i:02d}') for i in range(12)]
    for row in rows:
        row['quote'].update(price=11, high=11)
    run = run_for(rows)
    run.update(status='completed_observations', candidates=[], scanSlot='live', dataQuality={'snapshot_count': 100})
    selection = build_strategy_publication(run)
    assert len(selection['heatWatch']) == 12 and not selection['items']
    run['strategySelection'] = selection
    assert displayable_run(run)
    saved = PicksPublications(tmp_path).publish(run, lambda: [], reason='scan')
    assert saved['heatWatch'] == selection['heatWatch']
    assert displayable_run({**run, 'publishedPicks': saved}, historical=True)


def test_known_future_unlock_is_dated_risk_and_unseen_unlock_is_ignored():
    row = candidate('600001')
    event = {'eventDate': '2026-11-23', 'source': '解禁日历', 'firstSeenAt': STAMP,
             'observedAt': STAMP, 'availableAt': STAMP, 'floatRatioPct': .12}
    row['precisionDecision'] = {'sourceContext': {'code': row['code'], 'decisionAt': STAMP, 'unlocks': [event]}}
    now = datetime.fromisoformat(STAMP)
    assert signals._unlock(row, now)['points'] < 0
    event['firstSeenAt'] = '2026-11-20T10:30:00+08:00'
    assert signals._unlock(row, now) is None
