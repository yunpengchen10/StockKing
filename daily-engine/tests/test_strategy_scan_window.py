from datetime import datetime, timedelta
from threading import Event
from types import SimpleNamespace

import pytest

from src.services import software_market
from src.services.yao_scout import minute_history, strategy_market
from src.services.yao_scout.strategy_channels import strategy_window
from tests.test_local_quote_integration import make_service


@pytest.mark.parametrize(('clock', 'ready', 'first'), [
    ('09:20', False, '09:42'), ('09:38', False, '09:42'),
    ('09:41', False, '09:42'), ('09:42', True, '09:42'),
    ('12:30', True, '09:42'), ('13:07', False, '13:12'),
    ('13:12', True, '13:12'), ('15:15', True, '13:12'),
])
def test_window_starts_with_twelve_completed_bars_in_one_session(clock, ready, first):
    cutoff = datetime.fromisoformat(f'2026-11-23T{clock}:00+08:00')
    window = strategy_window(cutoff)
    assert window['windowReady'] is ready
    assert datetime.fromisoformat(window['earliestEligibleAt']).strftime('%H:%M') == first


@pytest.mark.parametrize(('clock', 'collect', 'selection', 'needs_volume'), [
    ('09:38', False, 'all', True), ('09:54', True, 'all', True), ('09:54', True, 'theme_lead', False)])
def test_scan_collects_peers_in_parallel_and_retries_only_missing_paths(
        monkeypatch, tmp_path, clock, collect, selection, needs_volume):
    cutoff = datetime.fromisoformat(f'2026-11-23T{clock}:00+08:00')
    service, _, _, _ = make_service(monkeypatch, cutoff, tmp_path)
    index = {'status': 'observed', 'code': '000300', 'name': '沪深300', 'source': 'fixture',
             'sourceTime': cutoff.isoformat(), 'previousClose': 3800,
             'points': [{'price': 3900 + i, 'sourceTime': (cutoff - timedelta(minutes=15-i)).isoformat()}
                        for i in range(16)]}
    calls, overlap = [], []
    started = Event()
    def market(codes, board, at, covered, deadline, *, peers_only=False, benchmark=True, require_candidate_activity=True):
        assert require_candidate_activity is needs_volume
        calls.append((at, peers_only, benchmark))
        if peers_only:
            started.set()
        return {'stocks': {}, 'benchmark': index if benchmark else {}, 'providerPlanned': 1}

    def minutes(code, at, cache, **kwargs):
        overlap.append(started.wait(timeout=.5) if collect else started.is_set())
        return {'metrics': {}, 'gaps': []}

    client = SimpleNamespace(available=True, bars=lambda *a, **kw: {},
                             theme_context=lambda **kw: {}, snapshot=lambda **kw: None,
                             enrich_snapshot_quotes=lambda frame, **kw: frame)
    monkeypatch.setattr(software_market.SoftwareMarketClient, 'from_environment', lambda: client)
    monkeypatch.setattr(strategy_market, 'fetch_strategy_paths', market)
    monkeypatch.setattr(minute_history, 'fetch_bar_evidence', minutes)
    service.minute_fetcher = None
    result = service.run('live', strategy_id=selection)
    assert overlap == [collect]
    assert calls == ([(cutoff, True, True), (cutoff, False, False)] if collect else [])
    packet = result['strategyMarketEvidence']
    assert packet['windowReady'] is collect
    assert bool(packet['benchmark']) is collect
