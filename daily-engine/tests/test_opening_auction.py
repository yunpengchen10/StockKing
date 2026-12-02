from datetime import datetime

import pandas as pd
import pytest

from src.services.public_market_quotes import TZ, _assess, adapt_public_quote
from src.services.yao_scout.opening_auction import build_auction
from tests.test_local_quote_integration import make_service


def at(clock):
    return datetime.fromisoformat('2026-11-24T'+clock).replace(tzinfo=TZ)


def raw(code='002242', price=10.5, shares=200000, **changes):
    row = dict(code=code, name='示例股份', source='tencent', transport='https', price=price, open=price,
               high=price, low=price, previous_close=10., volume_shares=shares, amount_cny=shares*price,
               source_time=at('09:25:00').isoformat(), fetched_at=at('09:25:01').isoformat(),
               order_book_valid=False, limit_up=11., limit_down=9., source_url='https://hq.sinajs.cn/')
    return {**row, **changes}


def adapted(rows, now):
    assessed = _assess(rows[0]['code'], [{'observations':rows, 'errors':{}}], now)
    return adapt_public_quote({'quotes':[assessed]}, assessed)


def test_auction_print_holds_only_until_continuous_trading():
    row = adapted([raw()], at('09:27:00'))
    assert row['is_stale'] and not row['execution_verified']
    assert row['opening_print']['price'] == 10.5
    assert adapted([raw()], at('09:30:00'))['opening_print'] is None


@pytest.mark.parametrize('changes', [
    {'source_time':at('09:24:59').isoformat()}, {'source_time':at('09:26:00').isoformat()},
    {'fetched_at':at('09:27:01').isoformat()}, {'volume_shares':0}, {'amount_cny':1},
    {'open':10}, {'low':9}, {'source_time':'2026-11-23T09:25:00+08:00'}])
def test_unconfirmed_fields_do_not_qualify(changes):
    assert adapted([raw(**changes)], at('09:27:00'))['opening_print'] is None


def test_conflicting_prices_do_not_form_a_print():
    assert adapted([raw(),raw(source='tencent',price=10.4)], at('09:27:00'))['opening_print'] is None


def test_official_schedule_publishes_and_preserves_history(monkeypatch, tmp_path):
    start = at('09:15:00')
    service, tick, events, saved = make_service(monkeypatch, start, tmp_path)
    samples = [raw(), raw('600001', 10., 10000), raw('600002', 9.95, 12000),raw('600003',11.,300000)]
    service.yao._fetch_snapshot = lambda: pd.DataFrame([
        {'code':r['code'], 'name':r['name'], 'industry':'家用电器','price':10} for r in samples])
    # Three quote fields (price, shares and amount) must refer to the actual
    # opening cross. A first response before the source updates is retried.
    def frozen_quotes(codes):
        events.append(('quotes',tick[0]))
        return {r['code']:adapted([r], tick[0]) for r in samples if r['code'] in codes}
    service._quotes = frozen_quotes
    result = service.run('0925', official=True)
    assert result['scanSlot'] == '0925' and result['delivery']['target_at'] == at('09:25:00').isoformat()
    assert not result['learningLedger']['officialCollectionEligible']
    assert result['auctionAssessment']['validatedPrintCount'] == 4
    frozen = result['publishedPicks']['items']
    assert len(frozen) == 1 and frozen[0]['code'] == '002242'
    assert frozen[0]['basisLabel'] == '竞价成交价' and not frozen[0]['entryEligible']
    assert '家用电器' in frozen[0]['reasons'][1]
    from src.services.stock_king_publications import PicksPublications
    assert PicksPublications(tmp_path).get(result['run_id'])['items'] == frozen


def test_missing_quotes_preserve_explicit_coverage():
    items, report = build_auction([{'code':'002242','name':'九阳股份'}], {}, {}, at('09:26:00'), 5)
    assert not items and report['validatedPrintCount'] == 0 and report['researchedCount'] == 1
    assert sum(report['excludedCounts'].values()) == 1

def test_sina_only_cannot_publish_a_limit_up_stock():
    now = at('09:26:00')
    rows = [raw('002242', 11., 200000, source='sina', limit_up=None),
            raw('600001', 10., 10000), raw('600002', 9.95, 12000)]
    queue = [{'code':r['code'], 'name':r['name']} for r in rows]
    quotes = {r['code']: adapted([r], now) for r in rows}
    items, report = build_auction(queue, quotes, {}, now, 5)
    assert not items and report['validatedPrintCount'] == 3
    assert report['excludedCounts']['当日涨停价来源未核实'] == 1


def test_explicit_preauction_limit_can_verify_a_sina_print():
    now = at('09:26:00')
    print_row = raw(source='sina', limit_up=None)
    band = raw(source_time=at('09:24:51').isoformat(), fetched_at=at('09:24:52').isoformat())
    result = adapted([print_row, band], now)['opening_print']
    assert result['source'] == 'sina' and result['limitUp'] == 11.
    assert result['limitSource'] == 'tencent' and result['limitSourceTime'] == band['source_time']
    assert adapted([print_row, {**band, 'previous_close':9.}], now)['opening_print']['limitUp'] is None
