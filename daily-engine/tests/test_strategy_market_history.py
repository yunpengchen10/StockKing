from datetime import date, datetime, timedelta

from src.services.yao_scout.strategy_market import prefer_strategy_path, provider_path
from src.services.yao_scout.strategy_outcomes import summarize_strategy_outcomes


def test_minute_path_blocks_partial_future_and_other_symbol_and_uses_interval_units():
    symbol = 'sh000300'
    qt = [''] * 31
    qt[1:5] = ['沪深300', '000300', '3990', '3980']
    qt[30] = '20261119103352'
    root = {'qt': {symbol: qt}, 'data': {'date': '20261119', 'data': [
        '1030 3981 8123 900000', '1031 3982 8128 910000',
        '1032 3984 8135 921000', '1033 3990 8145 930000', '1034 3991 8150 940000']}}
    cutoff = datetime.fromisoformat('2026-11-19T10:34:00+08:00')
    payload = {'code': 0, 'data': {symbol: root}}
    path = provider_path(payload, symbol, cutoff)
    assert path['sourceTime'] == '2026-11-19T10:33:00+08:00'
    assert path['points'][-1] == {'sourceTime': path['sourceTime'], 'price': 3984, 'amount': 11000, 'volume': 700}
    assert path['previousClose'] == 3980
    assert not provider_path(payload, 'sz000300', cutoff)
    assert not provider_path(payload, symbol, cutoff.replace(day=20))
    qt[2] = '000001'
    assert not provider_path(payload, symbol, cutoff)


def test_choose_single_complete_current_session_path_and_preserve_source():
    end = datetime.fromisoformat('2026-11-19T13:20:00+08:00')
    def packet(source, points):
        return {'code': '600001', 'source': source, 'volumeKind': 'interval', 'volumeUnit': 'shares',
                'points': [{'sourceTime': (end - timedelta(minutes=m)).isoformat(), 'price': 10, 'volume': 100}
                           for m in points]}
    a = packet('archive', range(11, -1, -1))
    b = packet('provider', [115, 114, 113, 15, 14, 8, 7, 6, 5, 4, 3, 2, 1, 0])
    winner = prefer_strategy_path(a, b, end)
    assert winner['source'] == 'archive' and winner['points'] == a['points']
    assert len(prefer_strategy_path({}, b, end)['points']) == 9
    assert not prefer_strategy_path(packet('archive', [111, 110]), {}, end)
    assert not prefer_strategy_path(packet('archive', [5, 4, 3]), {}, end)
    assert not prefer_strategy_path(a, {**b, 'code': '600002'}, end)
    index = {**a, 'code': '000300'}
    corr = {**index, 'source': 'verified index', 'previousClose': 3900}
    assert prefer_strategy_path(index, corr, end) == {**corr, 'sourceTime': end.isoformat()}


def test_representative_peer_request_and_benchmark_retry_use_distinct_symbol_sets(monkeypatch):
    from time import monotonic
    from src.services.yao_scout import strategy_market
    planned = []
    def record(fetch, symbols, **kwargs):
        planned.append(list(symbols))
        return [], list(symbols)
    monkeypatch.setattr(strategy_market, 'bounded_fetch_map', record)
    group = {'id': 'verified', 'memberCodes': ['600001', '600002', '600003', '600004']}
    board = {'status': 'unavailable', 'themes': [], 'peerGroups': [group]}
    cutoff = datetime.fromisoformat('2026-11-19T10:30:00+08:00')
    candidates = ['600001', '600005']
    early = strategy_market.fetch_strategy_paths(candidates, board, cutoff, {}, monotonic()+1, peers_only=True)
    assert early['providerPlanned'] == 4 and planned[0] == ['sh000300', 'sh600001', 'sh600002', 'sh600003', 'sh600004']
    late = strategy_market.fetch_strategy_paths(candidates, board, cutoff, {code: {} for code in group['memberCodes']},
                                               monotonic()+1, benchmark=False)
    assert late['providerPlanned'] == 1 and planned[1] == ['sh600005']


def test_stats_measure_published_hits_per_version_from_frozen_reference_and_verified_target_close():
    channels = [{'id': 'a', 'name': '甲', 'version': 'v1'}, {'id': 'b', 'name': '乙', 'version': 'v2'}]
    day = '2026-11-13T10:30:00+08:00'
    def stock(code, matches):
        return {'code': code, 'price': 10, 'strategyMatches': matches}
    doc = {'asOf': day, 'status': 'published', 'ruleSnapshots': channels, 'channels': channels, 'items': [
        stock('600001', channels), stock('600002', channels[:1]), stock('600003', channels[1:])]}
    def quote(_, code, target, now):
        assert target == '2026-11-16'
        return {'status': 'verified' if code != '600003' else 'missing_close', 'price_basis': 'unadjusted',
                'close': {'600001': 10.5, '600002': 9.5}.get(code)}
    args = {'calendar': lambda *_: [date(2026,11,13), date(2026,11,16)], 'close_reader': quote}
    evidence = summarize_strategy_outcomes([doc, {**doc, 'status': 'unrecorded'}, {**doc, 'ruleSnapshots': []}],
                                          '.', as_of='2026-11-16T15:01:00+08:00', **args)
    assert [(r['total'], r['observed'], r['up'], r['bigUp'], r['bigDown']) for r in evidence['groups']] == [
        (2, 2, 1, 1, 1), (2, 1, 1, 1, 0)]
    pending = summarize_strategy_outcomes([doc], '.', as_of='2026-11-16T14:59:59+08:00', **args)
    assert all(r['total'] == 2 and not r['observed'] for r in pending['groups'])
    assert [(r['notDue'], r['missingEvidence']) for r in pending['groups']] == [(2, 0), (2, 0)]
    assert [(r['notDue'], r['missingEvidence']) for r in evidence['groups']] == [(0, 0), (0, 1)]
    no_calendar = summarize_strategy_outcomes([doc], '.', as_of='2026-11-16T15:01:00+08:00', calendar=lambda *_: [])
    assert all((r['calendarPending'], r['notDue'], r['missingEvidence']) == (2, 0, 0)
               for r in no_calendar['groups'])


def test_first_publication_per_stock_day_keeps_earliest_price_and_separates_versions():
    first = {'id': 'a', 'name': '甲', 'version': '1'}
    changed = {**first, 'version': '2'}
    def publication(clock, rule, price):
        stamp = '2026-11-13T' + clock + ':00+08:00'
        return {'asOf': stamp, 'publishedAt': stamp, 'status': 'published', 'ruleSnapshots': [rule],
                'channels': [rule], 'items': [{'code': '600001', 'price': price, 'strategyMatches': [rule]}]}

    docs = [publication('14:55', first, 12), publication('09:55', changed, 12), publication('09:40', first, 10)]
    results = summarize_strategy_outcomes(docs, '.', as_of='2026-11-16T15:01:00+08:00',
        calendar=lambda *_: [date(2026, 11, 16)],
        close_reader=lambda *_: {'status': 'verified', 'price_basis': 'unadjusted', 'close': 11})['groups']
    by_version = {r['version']: r for r in results}
    assert (by_version['1']['observed'], by_version['1']['up']) == (2, 1)
    unique = by_version['1']['firstPerStockDay']
    assert (unique['total'], unique['observed'], unique['up'], unique['observedDays']) == (1, 1, 1, 1)
    assert by_version['2']['firstPerStockDay']['bigDown'] == 1


def test_custom_outcomes_separate_frozen_base_versions_and_merge_equivalent_snapshots():
    channel = {'id': 'custom.market', 'name': '我的策略', 'version': '1'}
    def doc(base, fallback=False):
        rule = {**channel, 'baseStrategy': 'theme_lead'}
        snapshots = [rule]
        if base:
            frozen = {'id': 'theme_lead', 'name': '题材先手', 'version': base}
            if fallback:
                snapshots.append(frozen)
            else:
                rule['baseRule'] = frozen
        return {'asOf': '2026-11-13T10:30:00+08:00', 'status': 'published', 'ruleSnapshots': snapshots,
                'channels': [channel], 'items': [{'code': '600001', 'price': 10, 'strategyMatches': [channel]}]}

    results = summarize_strategy_outcomes([doc('1'), doc('2'), doc('2', True), doc(None)], '.',
                                          as_of='2026-11-13T15:00:00+08:00')['groups']
    assert {row['baseVersion']: (row['total'], row['firstPerStockDay']['total']) for row in results} == {
        '1': (1, 1), '2': (2, 1), None: (1, 1)}
