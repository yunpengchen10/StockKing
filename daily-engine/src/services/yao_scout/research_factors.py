"""Point-in-time research factors. No requests, language models or invented data.

Scores are unvalidated rule values, not probabilities. Market snapshots are an
observation archive, never a historical-universe reconstruction from today's list.
"""
from __future__ import annotations

from contextlib import closing as close_connection
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
from statistics import mean
from zoneinfo import ZoneInfo

import pandas as pd

from .research_policy import DEFAULT_PARAMETERS

TZ = ZoneInfo('Asia/Shanghai')
VERSION = 'research-factors-v1'
EMOTION_EVIDENCE_VERSION = 'explicit-limit-observations-v2'
EMOTION_METRICS = {
    'advancing_pct': ('higher', 'observed_count', '上涨家数 / 有效价格观察家数'),
    'limit_up_pct': ('higher', 'limit_observed_count', '当前处于显式涨停价的家数 / 有效限价观察家数'),
    'limit_down_pct': ('lower', 'limit_observed_count', '当前处于显式跌停价的家数 / 有效限价观察家数'),
    'broken_board_pct': ('lower', 'touched_count', '当日已触及涨停价且当前未封板家数 / 已触板家数；不是炸板次数'),
    'previous_limit_premium_pct': ('higher', 'previous_limit_matched_count', '昨日收盘涨停群体相对昨日收盘价的当刻平均收益率'),
    'previous_limit_promotion_pct': ('higher', 'previous_limit_matched_count', '昨日收盘涨停群体当刻再次涨停家数 / 有效匹配群体家数'),
}


def _number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _at(value):
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
        return result.astimezone(TZ) if result.tzinfo is not None else None
    except (TypeError, ValueError):
        return None


def _source_at(value):
    """Provider wall-clock strings are Shanghai time; date-only is not a clock."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=TZ) if value.tzinfo is None else value.astimezone(TZ)
    if not re.search(r'[T ]\d{2}:\d{2}', str(value or '')):
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
        return parsed.replace(tzinfo=TZ) if parsed.tzinfo is None else parsed.astimezone(TZ)
    except ValueError:
        return None


@lru_cache(maxsize=128)
def _sessions(start, end):
    try:
        import exchange_calendars as xcals
        return [stamp.date() for stamp in xcals.get_calendar('XSHG').sessions_in_range(start, end)]
    except Exception:
        return []


def _packet(cutoff, **extra):
    return {'version': VERSION, 'score': None, 'status': 'unavailable',
            'asOf': cutoff.isoformat() if cutoff else None, 'features': {}, 'gaps': [],
            'validationStatus': 'unvalidated_starting_points', **extra}


def _clamp(value):
    return min(100., max(0., value))


def _emotion_diagnostics(features, history, expected, policy, cutoff, as_of=None, slot=None):
    """Independent shadow axes, never a second weighted score or admission gate."""
    minimum = int(policy['historySessions'])
    fresh = bool(cutoff and as_of and 0 <= (cutoff - as_of).total_seconds() <= policy['maxSourceAgeSeconds'])
    metrics = {}
    for key, (direction, count_key, definition) in EMOTION_METRICS.items():
        value = _number(features.get(key))
        samples = [(day.isoformat(), _number(history.get(day.isoformat(), {}).get(key))) for day in expected]
        samples = [(day, number) for day, number in samples if number is not None]
        sufficient = len(expected) == minimum and len(samples) == minimum
        gaps = ([] if value is not None else ['current_measurement_unavailable'])
        if not sufficient:
            gaps.append('insufficient_same_slot_history')
        if not fresh:
            gaps.append('current_snapshot_unavailable_or_stale')
        rank = None
        if sufficient and value is not None and fresh:
            values = [number for _, number in samples]
            rank = 100 * (sum(item < value for item in values) + .5 * sum(item == value for item in values)) / len(values)
        metrics[key] = {
            'value': value, 'available': value is not None,
            'definition': definition, 'favorableDirection': direction,
            'currentSampleCount': features.get(count_key),
            'historySampleCount': len(samples), 'requiredHistorySessions': minimum,
            'historyMean': mean(number for _, number in samples) if sufficient else None,
            'empiricalPercentile': rank,
            'favorablePercentile': (100 - rank if direction == 'lower' else rank) if rank is not None else None,
            'missing': gaps,
        }
    ranked = sum(item['empiricalPercentile'] is not None for item in metrics.values())
    return {
        'version': 'emotion-diagnostics-v1', 'shadowOnly': True,
        'measurementVersion': EMOTION_EVIDENCE_VERSION,
        'validationStatus': 'unvalidated_descriptive_diagnostics',
        'status': 'observed' if ranked == len(metrics) else 'partial' if ranked else 'insufficient' if fresh else 'unavailable',
        'asOf': as_of.isoformat() if as_of else None,
        'availableAtCutoff': cutoff.isoformat() if cutoff else None,
        'baseline': {'slot': slot, 'slotMinutes': policy['slotMinutes'], 'sessions': minimum,
                     'method': 'previous_exchange_sessions_same_slot_midrank',
                     'rankDirection': 'empiricalPercentile rises with raw value; favorablePercentile follows favorableDirection'},
        'metrics': metrics,
        'missingMetrics': [key for key, item in metrics.items() if item['missing']],
        'aggregation': 'none; correlated axes are not repeatedly weighted and no trading gate is changed',
        'interpretationLimits': ['行情代理指标不等同于投资者心理或主力意图', '日内最高价不能识别炸板次数、回封顺序或排队成交能力'],
    }


def _explicit_market_limits(observation, row, previous, price, stamp, received, policy):
    """Only provider limits from an available observation; no ±10% inference."""
    if any(str(item.get(key)).lower() in {'true', '1', 'yes'}
           for item in (observation, row)
           for key in ('no_price_limit', 'corporate_action', 'suspended')):
        return None, None
    upper, lower = (_number(observation.get(key)) if not isinstance(observation.get(key), bool) else None
                    for key in ('limit_up', 'limit_down'))
    if (upper is None or lower is None or not 0 < lower < upper
            or not lower - .005 <= price <= upper + .005
            or (previous is not None and not lower < previous < upper)):
        return None, None
    evidence = observation.get('price_limit_evidence')
    if evidence is not None:
        if not isinstance(evidence, dict) or evidence.get('method') != 'explicit_provider_fields' or evidence.get('status') != 'observed':
            return None, None
        evidence_at = _source_at(evidence.get('source_time'))
        if (not evidence.get('source') or evidence_at is None or evidence_at > stamp
                or evidence_at.date() != stamp.date()
                or (stamp - evidence_at).total_seconds() > policy['maxSourceAgeSeconds']
                or evidence_at > received):
            return None, None
        evidence_previous = _number(evidence.get('previous_close'))
        if previous is None or evidence_previous is None or abs(previous - evidence_previous) > .005:
            return None, None
        if any(_number(evidence.get(key)) != value for key, value in (('limit_up', upper), ('limit_down', lower))):
            return None, None
    return upper, lower


def _forecast_event_factor(context, cutoff, *, half_life_sessions=None, calendar_provider=None):
    """Positive *net-profit forecasts* only; firstSeen gates knowledge, not hype.

Decay starts at the announcement's conservative availability date, so finding
an old announcement later or downloading it again cannot renew its freshness.
Known negative events are left to the independent precision risk gate.
"""
    now = _at(cutoff)
    out = _packet(now, source='archived_disclosures', socialSentimentAvailable=False)
    if now is None:
        out['gaps'].append('截止时间缺少明确时区')
        return out
    policy = DEFAULT_PARAMETERS['researchFactors']['C']
    half_life = _number(half_life_sessions if half_life_sessions is not None else policy['halfLifeSessions'])
    if not half_life or half_life <= 0:
        out['gaps'].append('事件半衰期无效')
        return out
    context = context or {}
    if not (context.get('coverage') or {}).get('forecast'):
        out['gaps'].append('业绩预告覆盖未知，不能当作无事件')
        return out
    positive_types = policy['positiveTypes']
    valid, invalid, deduplicated = {}, 0, 0
    for event in context.get('forecasts') or []:
        if not isinstance(event, dict):
            invalid += 1
            continue
        observed, available, first = (_at(event.get(key)) for key in ('observedAt', 'availableAt', 'firstSeenAt'))
        try:
            published = datetime.combine(date.fromisoformat(str(event.get('publishedDate'))[:10]) + timedelta(days=1), time(), TZ)
        except ValueError:
            published = None
        if (not event.get('source') or not all((observed, available, first, published))
                or not (first <= observed <= now and max(published, first) <= available <= now)):
            invalid += 1
            continue
        identity = event.get('eventId') or hashlib.sha256(json.dumps(
            [event.get(k) for k in ('source', 'reportPeriod', 'publishedDate', 'type', 'metric', 'changePct')],
            ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        if identity in valid:
            deduplicated += 1
            continue
        valid[identity] = (event, published)
    out['features'].update(verified_event_count=len(valid), rejected_event_count=invalid,
                           duplicate_event_count=deduplicated, half_life_sessions=half_life)
    if invalid:
        out['gaps'].append('公告来源或可知时间无效，覆盖不能视作完整')
        return out
    strengths, ages = [], []
    for event, published in valid.values():
        weight = positive_types.get(event.get('type'))
        if weight is None or '净利润' not in str(event.get('metric') or ''):
            continue
        growth = _number(event.get('changePct'))
        if growth is not None and growth <= 0:
            out['gaps'].append('正面预告类型与变动方向矛盾，未生成催化分')
            return out
        days = sorted(set((calendar_provider or _sessions)(published.date(), now.date())))
        if not days or days[-1] > now.date():
            out['gaps'].append('交易日历不可用，未把自然日伪装为交易日衰减')
            return out
        # Count completed intervening session dates, not repeated intraday calls.
        age = max(0, len(days) - 1)
        strengths.append(float(weight) * .5 ** (age / half_life))
        ages.append(age)
    out['features']['positive_event_count'] = len(strengths)
    if ages:
        out['features']['youngest_positive_age_sessions'] = min(ages)
    out.update(score=round(_clamp(policy['neutralScore'] + policy['positiveScale'] * max(strengths, default=0.)), 6),
               status='observed', decayBasis='announcement_availability; firstSeenAt limits knowledge',
               eventIds=sorted(valid))
    # Financials are contextual observations, never an invented earnings surprise.
    financial = context.get('financials') or {}
    times = [_at(financial.get(key)) for key in ('observedAt', 'availableAt', 'firstSeenAt')]
    if financial.get('source') and all(stamp is not None and stamp <= now for stamp in times):
        for key in ('profitGrowthPct', 'revenueGrowthPct', 'roePct'):
            value = _number(financial.get(key))
            if value is not None:
                out['features']['financial_' + key] = value
    return out


DISCLOSURE_CATEGORIES = {
    'scheduled': r'业绩说明会|产品发布会|投资者交流会|股东大会|股东会|新产品',
    'order': r'中标|签订|签署|合同|订单',
    'industry': r'投产|量产|批准|认证|产品|技术|产业|投资|项目',
    'policy': r'实施|发布|印发|通知|政策|补贴|补助',
    'capital_action': r'回购|增持|重组|收购',
}
DISCLOSURE_NEGATIVE_TERMS = r'终止|取消|解除|未中标|风险提示|尚未签署|不存在|未签订|传闻|澄清'


def event_factor(context, cutoff, *, half_life_sessions=None, calendar_provider=None):
    """Use observed forecasts and explicitly linked, archived disclosures.

    Optional ``context['disclosures']`` schema: code, eventId, category
    (order/policy/industry/capital_action), impact (positive/negative/neutral),
    source, sourceUrl, title/body, evidenceText (verbatim excerpt), publishedAt
    (or publishedDate), firstSeenAt, availableAt, observedAt. coverage.disclosures
    describes the connected archive; absent coverage remains unknown. A policy
    needs the security association supplied by that archive, not an inferred
    sector-wide benefit. No request, keyword-based news search or AI is used.

    Category/impact labels are inspectable research hypotheses, not verified
    economic benefit. Negative terms in the quoted content suppress a positive
    catalyst and remain visible; they do not introduce a new trading veto.
    """
    context = context or {}
    out = _forecast_event_factor(context, cutoff, half_life_sessions=half_life_sessions,
                                 calendar_provider=calendar_provider)
    now = _at(cutoff)
    coverage = context.get('coverage') or {}
    out['coverage'] = {'forecast': 'covered' if coverage.get('forecast') else 'unknown',
                       'disclosures': 'covered' if coverage.get('disclosures') else 'unknown',
                       'socialSentiment': 'unavailable'}
    out['disclosureEvidence'] = []
    if now is None or not coverage.get('disclosures'):
        return out
    policy = DEFAULT_PARAMETERS['researchFactors']['C']
    half_life = _number(half_life_sessions if half_life_sessions is not None else policy['halfLifeSessions'])
    if not half_life or half_life <= 0:
        return out
    strengths, ages, discovery_ages, seen, invalid = [], [], [], set(), 0
    if (context.get('disclosureCoverage') or {}).get('complete') is False:
        out['coverage']['disclosures'] = 'partial'
    for event in context.get('disclosures') or []:
        if not isinstance(event, dict):
            invalid += 1
            continue
        code = str(event.get('code') or '')
        text = '\n'.join(str(event.get(key) or '') for key in ('title', 'body'))
        excerpt = str(event.get('evidenceText') or '').strip()
        identity = str(event.get('eventId') or '')
        observed, available, first = (_at(event.get(key)) for key in ('observedAt', 'availableAt', 'firstSeenAt'))
        published = _at(event.get('publishedAt'))
        if published is None and not event.get('publishedAt'):
            try:
                published_day = date.fromisoformat(str(event.get('publishedDate'))[:10])
                # An archived public listing proves the title was knowable at
                # firstSeenAt even if the vendor supplies only a calendar date.
                # Midnight is an age anchor, never an invented publication time.
                observed_listing = event.get('availabilityBasis') == 'observed_public_listing_date_only'
                published = datetime.combine(published_day + timedelta(days=0 if observed_listing else 1), time(), TZ)
            except ValueError:
                pass
        if (not re.fullmatch(r'\d{6}', code) or (context.get('code') and str(context['code']) != code)
                or not identity or not event.get('source')
                or not re.match(r'^https?://[^/\s]+(?:/|$)', str(event.get('sourceUrl') or ''))
                or not excerpt or excerpt not in text or event.get('category') not in DISCLOSURE_CATEGORIES
                or event.get('impact') not in {'positive', 'negative', 'neutral'}
                or not all((observed, available, first, published))
                or not first <= observed <= now or not max(published, first) <= available <= observed):
            invalid += 1
            continue
        if identity in seen:
            continue
        seen.add(identity)
        risk_terms = sorted(set(re.findall(DISCLOSURE_NEGATIVE_TERMS, text)))
        positive = (event['impact'] == 'positive' and event.get('evidenceScope') != 'title_only' and not risk_terms
                    and re.search(DISCLOSURE_CATEGORIES[event['category']], excerpt) is not None)
        discovery = bool(event.get('researchCandidate') and not risk_terms
                         and re.search(DISCLOSURE_CATEGORIES[event['category']], excerpt))
        packet = {key: event.get(key) for key in ('code', 'eventId', 'category', 'impact', 'source',
                  'sourceUrl', 'title', 'evidenceText', 'publishedAt', 'publishedDate',
                  'firstSeenAt', 'availableAt', 'observedAt', 'availabilityBasis', 'evidenceScope', 'eventDate', 'eventDateBasis')}
        packet.update(positiveCatalyst=bool(positive), researchCandidate=discovery, disclosedRiskTerms=risk_terms,
                      meaning='已披露文本与可知时间核验；类别标签不是收益保证')
        out['disclosureEvidence'].append(packet)
        if not positive and not discovery:
            continue
        days = sorted(set((calendar_provider or _sessions)(published.date(), now.date())))
        if not days or days[-1] > now.date():
            invalid += 1
            packet['positiveCatalyst'] = False
            packet['researchCandidate'] = False
            packet['gap'] = 'exchange_calendar_unavailable'
            continue
        age = max(0, len(days) - 1)
        if positive:
            strengths.append(.5 ** (age / half_life))
            ages.append(age)
        if discovery:
            discovery_ages.append(age)
    out['features'].update(disclosure_event_count=len(seen), rejected_disclosure_count=invalid,
                           positive_disclosure_count=len(strengths), discovery_event_count=len(discovery_ages))
    if discovery_ages:
        out['features']['youngest_discovery_age_sessions'] = min(discovery_ages)
    if invalid:
        out['coverage']['disclosures'] = 'partial'
        out['gaps'].append('部分扩展公告缺来源、原文关联或可知时间，未用于催化')
    base_score = out.get('score')
    # A valid linked disclosure can supply a positive research catalyst even
    # when forecast coverage is absent. Missing coverage remains explicit.
    if strengths:
        extended_score = _clamp(policy['neutralScore'] + policy['positiveScale'] * max(strengths))
        out['score'] = round(max(base_score if base_score is not None else policy['neutralScore'], extended_score), 6)
        out['status'] = 'observed'
        out['features']['positive_event_count'] = out['features'].get('positive_event_count', 0) + len(strengths)
        previous_age = out['features'].get('youngest_positive_age_sessions')
        out['features']['youngest_positive_age_sessions'] = min(ages + ([previous_age] if previous_age is not None else []))
        out['decayBasis'] = 'original_publication_availability; firstSeenAt limits knowledge'
    elif base_score is None and not invalid and not coverage.get('forecast') and seen:
        out.update(score=policy['neutralScore'], status='observed')
        out['features'].setdefault('positive_event_count', 0)
    out['eventIds'] = sorted(set(out.get('eventIds') or []) | seen)
    return out


def _limit_price(previous, rate):
    return float((Decimal(str(previous)) * (1 + Decimal(str(rate)) / 100)).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP))


def character_factor(daily_history, cutoff, *, limit_pct=None, price_basis=None,
                     lookback=None, min_events=None, calendar_provider=None):
    """Mature next-session paths after historical 10% limit-like closes.

Unadjusted prices are required. Where historical exchange limit prices are not
provided the packet explicitly describes the 10% price-pattern assumption;
it does not infer past ST status or claim all such days were exchange limits.
"""
    now = _at(cutoff)
    out = _packet(now, source='completed_unadjusted_daily_bars')
    if now is None:
        out['gaps'].append('截止时间缺少明确时区')
        return out
    policy = DEFAULT_PARAMETERS['researchFactors']['G']
    lookback = int(lookback if lookback is not None else policy['lookbackSessions'])
    minimum = int(min_events if min_events is not None else policy['minEvents'])
    rate = float(limit_pct if limit_pct is not None else policy['limitPct'])
    attrs = getattr(daily_history, 'attrs', {}) or {}
    basis = str(price_basis or attrs.get('price_basis') or attrs.get('adjustment') or '').lower()
    if basis not in {'unadjusted', 'none', 'raw', '不复权'}:
        out['gaps'].append('历史价格复权口径未明确为不复权，股性分为空')
        return out
    frame = daily_history.copy() if isinstance(daily_history, pd.DataFrame) else pd.DataFrame(daily_history or [])
    if 'date' not in frame and 'end' in frame:
        frame = frame.rename(columns={'end': 'date'})
    if not {'date', 'open', 'high', 'low', 'close'}.issubset(frame.columns):
        out['gaps'].append('历史日线OHLC字段不完整')
        return out
    rows = {}
    for raw in frame.to_dict('records'):
        try:
            day = date.fromisoformat(str(raw['date'])[:10])
        except ValueError:
            continue
        if day >= now.date():
            continue  # Even after close, this factor only consumes earlier sessions.
        if any(raw.get(key) is not None and (_at(raw[key]) is None or _at(raw[key]) > now)
               for key in ('observedAt', 'availableAt')):
            out['gaps'].append('历史行包含尚不可知或无效的可用时间')
            return out
        prices = {key: _number(raw.get(key)) for key in ('open', 'high', 'low', 'close')}
        if (any(value is None or value <= 0 for value in prices.values())
                or not prices['low'] <= min(prices['open'], prices['close']) <= max(prices['open'], prices['close']) <= prices['high']):
            out['gaps'].append('历史OHLC完整性检查失败')
            return out
        row = {**raw, **prices, 'date': day}
        if day in rows and any(rows[day][key] != row[key] for key in prices):
            out['gaps'].append('同一历史日期存在冲突价格')
            return out
        rows[day] = row
    # The window is exchange sessions preceding the decision, not the last N
    # supplied rows: suspensions and missing bars must not pull old events in.
    calendar_start = now.date() - timedelta(days=max(366, (lookback + 2) * 3))
    sessions = sorted(set((calendar_provider or _sessions)(calendar_start, now.date()))) if rows else []
    completed = [day for day in sessions if day < now.date()]
    if rows and (len(completed) < lookback or any(day > now.date() for day in sessions)):
        out['status'] = 'insufficient'
        out['gaps'].append('历史交易日历不完整，不能确认下一交易日路径已成熟')
        return out
    following_day = dict(zip(sessions, sessions[1:]))
    preceding_day = dict(zip(sessions[1:], sessions))
    event_days = set(completed[-lookback:])
    window_start = min(event_days) if event_days else now.date()
    if any(window_start <= day < now.date() and day not in completed for day in rows):
        out['gaps'].append('历史价格日期不属于已核验交易日历')
        return out
    kept_days = event_days | {preceding_day.get(window_start)}
    ordered = [rows[day] for day in sorted(rows) if day in kept_days]
    out['features']['history_sessions'] = len(ordered)
    out['features']['lookback_sessions'] = lookback
    def positive(*values):
        return next((number for value in values
                     if (number := _number(value)) is not None and number > 0), None)
    events, next_returns, reversals, assumed = [], [], [], 0
    for index in range(len(ordered) - 1):
        event, following = ordered[index:index + 2]
        previous = ordered[index - 1] if index else None
        if event['date'] not in event_days or following_day.get(event['date']) != following['date']:
            continue
        prior = positive(event.get('pre_close'), event.get('previous_close'))
        supplied_limit = positive(event.get('limit_up'))
        if not supplied_limit and prior is None:
            if previous is None or preceding_day.get(event['date']) != previous['date']:
                continue  # No provider reference and no immediately preceding bar.
            prior = previous['close']
        upper = supplied_limit or _limit_price(prior, rate)
        if abs(event['close'] - upper) > policy['priceTick'] / 2 or abs(event['high'] - event['close']) > policy['priceTick'] / 2:
            continue
        # Do not label an overnight corporate-action gap as continuation.
        next_previous = positive(following.get('pre_close'), following.get('previous_close'))
        if next_previous is not None and abs(next_previous - event['close']) > policy['priceTick']:
            continue
        next_returns.append((following['close'] / event['close'] - 1) * 100)
        reversals.append((1 - following['close'] / following['high']) * 100)
        events.append(event['date'].isoformat())
        assumed += supplied_limit is None
    out['features'].update(mature_event_count=len(events), assumed_limit_count=assumed,
                           required_events=minimum)
    if ordered:
        out['features']['last_close_location_pct'] = (100 * (ordered[-1]['close'] - ordered[-1]['low']) /
            (ordered[-1]['high'] - ordered[-1]['low']) if ordered[-1]['high'] > ordered[-1]['low'] else 50.)
    out.update(status='insufficient', eventDates=events,
               eventDefinition='historical supplied limit price or declared 10% unadjusted price pattern; not inferred historical ST status')
    if len(events) < minimum:
        out['gaps'].append(f'成熟历史事件{len(events)}个，少于{minimum}个，股性分为空')
        return out
    continuation = 100 * sum(value > 0 for value in next_returns) / len(next_returns)
    out['features'].update(next_session_positive_pct=continuation,
                           mean_next_session_return_pct=mean(next_returns),
                           mean_next_session_high_to_close_pct=mean(reversals))
    score = (policy['continuationWeight'] * continuation
             + policy['meanReturnWeight'] * _clamp(50 + policy['meanReturnScale'] * mean(next_returns))
             + policy['reversalWeight'] * _clamp(100 - policy['reversalScale'] * mean(reversals)))
    out.update(score=round(_clamp(score), 6), status='observed')
    return out


class MarketEmotionArchive:
    """Archive point-in-time full-mainboard observations; never fetch missing days."""
    def __init__(self, directory, *, calendar_provider=None, policy=None):
        self.path = Path(directory) / 'market-emotion.sqlite3'
        self.calendar = calendar_provider or _sessions
        self.policy = {**DEFAULT_PARAMETERS['researchFactors']['E'], **(policy or {})}

    def _database(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=20)
        try:
            db.execute('''CREATE TABLE IF NOT EXISTS observations (
                digest TEXT PRIMARY KEY, source_at TEXT NOT NULL, received_at TEXT NOT NULL,
                trading_day TEXT NOT NULL, slot TEXT NOT NULL, is_close INTEGER NOT NULL,
                payload TEXT NOT NULL)''')
        except BaseException:
            db.close()
            raise
        return db

    def observe(self, snapshot, cutoff, *, received_at=None):
        now, received = _at(cutoff), _at(received_at)
        out = _packet(now, source='archived_full_mainboard_snapshots', regime='unknown',
                      exposureMultiplier=None, socialSentimentAvailable=False)
        # A failed observation has no accepted source clock. Keep evaluation
        # time separate so an early return cannot look like fresh market data.
        out.update(asOf=None, evaluatedAt=now.isoformat() if now else None)
        out['emotionDiagnostics'] = _emotion_diagnostics({}, {}, [], self.policy, now)
        attrs = getattr(snapshot, 'attrs', {}) or {}
        received = received or _at(attrs.get('received_at'))
        if now is None or received is None or received > now:
            out['gaps'].append('快照接收时间未知、超前或缺少时区')
            return out
        frame = snapshot.copy() if isinstance(snapshot, pd.DataFrame) else pd.DataFrame(snapshot or [])
        if not {'code', 'name', 'price'}.issubset(frame.columns):
            out['gaps'].append('全主板快照字段不完整')
            return out
        source = attrs.get('snapshot_source') or attrs.get('source')
        if not source or source == 'unknown':
            out['gaps'].append('全主板目录来源未核验')
            return out
        directory_complete = attrs.get('directory_complete', attrs.get('complete'))
        enriched = 'market_quote' in frame.columns
        if attrs.get('complete') is False or directory_complete is False or (
                enriched and directory_complete is not True):
            out['gaps'].append('全主板目录完整性未确认，不能改变市场指标分母')
            return out
        if enriched:
            # The directory's old ranking fields retain their stale flag.
            # Current whole-universe quotes carry independent prices/clocks;
            # each is validated below against the unchanged directory size.
            source = attrs.get('market_quote_source')
            if source not in {'software:go/tencent', 'software:go/sina', 'software:go/sina+tencent'}:
                out['gaps'].append('全主板补强报价来源未核验')
                return out
            quote_sources = set(source.split('/', 1)[1].split('+'))
        elif attrs.get('stale'):
            out['gaps'].append('快照来源未知或标记为陈旧')
            return out
        frame['code'] = frame.code.astype(str).str.zfill(6)
        frame = frame.loc[frame.code.str.match(r'^(?:600|601|603|605|000|001|002|003)\d{3}$')
                          & ~frame.name.astype(str).str.contains(r'ST|退|整理|停牌', case=False, regex=True)]
        if frame.code.duplicated().any():
            out['gaps'].append('全主板股票代码重复，不能改变市场指标分母')
            return out
        universe = len(frame)
        if universe < self.policy['minimumUniverse']:
            out['gaps'].append('全主板覆盖数量不足，不能使用候选小样本代替市场')
            return out
        aggregate = _source_at(attrs.get('provider_timestamp') or attrs.get('source_time'))
        data, stamps, close_flags = {}, [], []
        for row in frame.to_dict('records'):
            # Enrichment attaches an entire provider observation. Never borrow
            # its clock for the older universe-selection price or high/low.
            observation = row
            if 'market_quote' in row:
                packet = row.get('market_quote')
                if (not isinstance(packet, dict) or packet.get('code') != row['code']
                        or packet.get('source') not in quote_sources):
                    continue
                observation = packet
            raw_stamp = observation.get('source_time') or observation.get('provider_timestamp')
            if observation is not row and raw_stamp is None:
                continue
            stamp = _source_at(raw_stamp) if raw_stamp is not None else aggregate
            if stamp is None or stamp > received or stamp.date() != now.date():
                continue
            closing = time(15, 0) <= stamp.time().replace(tzinfo=None) <= time(15, 5)
            if not closing and ((now - stamp).total_seconds() > self.policy['maxSourceAgeSeconds']
                                or (received - stamp).total_seconds() > self.policy['maxReceiptLagSeconds']):
                continue
            price = _number(observation.get('price'))
            previous = _number(observation.get('pre_close') or observation.get('previous_close'))
            previous = previous if previous is not None and previous > 0 else None
            change = _number(observation.get('change_pct'))
            if not price or price <= 0 or (previous is None and change is None):
                continue
            if previous is not None and previous > 0:
                change = (price / previous - 1) * 100
            high = _number(observation.get('high'))
            upper, lower = _explicit_market_limits(observation, row, previous, price, stamp, received, self.policy)
            data[row['code']] = {'price': price, 'previous_close': previous, 'change_pct': change,
                'up': abs(price - upper) < .005 if upper and upper > 0 else None,
                'down': abs(price - lower) < .005 if lower and lower > 0 else None,
                'limit_evidence': EMOTION_EVIDENCE_VERSION if upper and lower else None,
                'touched': high >= upper - .005 if high is not None and upper and price <= high <= upper + .005 else None}
            stamps.append(stamp)
            close_flags.append(closing)
        coverage = len(data) / universe if universe else 0
        out['features'].update(universe_count=universe, source_coverage=coverage, observed_count=len(data))
        if coverage < self.policy['minimumCoverage'] or not stamps:
            out['gaps'].append('真实源时间或价格覆盖不足；日期字段不充当盘中时间')
            return out
        at, is_close = min(stamps), all(close_flags)
        out['asOf'] = at.isoformat()
        out.update(receivedAt=received.isoformat(), source=str(source))
        features = out['features']
        features['advancing_pct'] = 100 * sum(row['change_pct'] > 0 for row in data.values()) / len(data)
        features['limit_observed_count'] = sum(row['up'] is not None for row in data.values())
        for label, key in (('limit_up_pct', 'up'), ('limit_down_pct', 'down')):
            known = [row[key] for row in data.values() if row[key] is not None]
            if len(known) / universe >= self.policy['minimumCoverage']:
                features[label] = 100 * sum(known) / len(known)
        touched = [row for row in data.values() if row['touched'] is not None and row['up'] is not None]
        if len(touched) / universe >= self.policy['minimumCoverage']:
            count = sum(row['touched'] for row in touched)
            features['touched_count'] = count
            if count:
                features['broken_board_pct'] = 100 * sum(row['touched'] and not row['up'] for row in touched) / count
        if 'broken_board_pct' not in features:
            out['gaps'].append('显式限价、最高价或触板样本不足，触板后当前未封比例未知；不推断炸板次数')
        slot = f'{at.hour:02d}:{(at.minute // self.policy["slotMinutes"]) * self.policy["slotMinutes"]:02d}'
        calendar = sorted(set(self.calendar(now.date() - timedelta(days=550), now.date())))
        if not calendar or now.date() not in calendar:
            out['gaps'].append('完整交易日历不可用，昨日群体与历史分位为空')
            calendar = []
        previous_days = [day for day in calendar if day < now.date()]
        packet = {'features': features, 'rows': data, 'source': str(source),
                  'measurementVersion': EMOTION_EVIDENCE_VERSION}
        digest = hashlib.sha256(json.dumps([at.isoformat(), packet], sort_keys=True).encode()).hexdigest()
        with close_connection(self._database()) as db, db:
            # Never replace first receipt or replay a snapshot before it was known.
            existing = db.execute('SELECT received_at FROM observations WHERE digest=?', (digest,)).fetchone()
            first_received = min(received.isoformat(), existing[0]) if existing else received.isoformat()
            prior = db.execute('SELECT source_at,received_at,trading_day,slot,is_close,payload FROM observations '
                               'WHERE source_at < ? AND received_at <= ? ORDER BY source_at,received_at',
                               (at.isoformat(), now.isoformat())).fetchall()
            if previous_days:
                # Derived features stored under this receipt must not use a
                # cohort that only became known after that receipt.
                closes = [row for row in prior if row[2] == previous_days[-1].isoformat() and row[4]
                          and row[1] <= received.isoformat()
                          and json.loads(row[5]).get('measurementVersion') == EMOTION_EVIDENCE_VERSION
                          and json.loads(row[5])['features'].get('limit_observed_count', 0) /
                              max(1, json.loads(row[5])['features'].get('universe_count', 0)) >= self.policy['minimumCoverage']]
                if closes:
                    old = json.loads(closes[-1][5])['rows']
                    cohort = [code for code, row in old.items() if row['up'] is True
                              and row.get('limit_evidence') == EMOTION_EVIDENCE_VERSION]
                    matched = [code for code in cohort if code in data and data[code]['previous_close']
                               and abs(data[code]['previous_close'] - old[code]['price']) <= .01]
                    if cohort and len(matched) / len(cohort) >= self.policy['minimumCoverage']:
                        features['previous_limit_cohort_count'] = len(cohort)
                        features['previous_limit_matched_count'] = len(matched)
                        features['previous_limit_cohort_coverage'] = len(matched) / len(cohort)
                        features['previous_limit_premium_pct'] = mean((data[code]['price'] / old[code]['price'] - 1) * 100 for code in matched)
                        if all(data[code]['up'] is not None for code in matched):
                            features['previous_limit_promotion_pct'] = 100 * sum(data[code]['up'] for code in matched) / len(matched)
            if 'previous_limit_premium_pct' not in features:
                out['gaps'].append('前一交易日完整收盘涨停群体未归档或覆盖不足，溢价及晋级未知')
            history = {}
            for row in prior:
                if row[3] == slot and row[2] < now.date().isoformat():
                    archived = json.loads(row[5])
                    # Old archives inferred ±10% limits. Do not silently mix
                    # those measurements into this definition's baseline.
                    if archived.get('measurementVersion') == EMOTION_EVIDENCE_VERSION:
                        history[row[2]] = archived['features']
            expected = previous_days[-int(self.policy['historySessions']):]
            features['same_slot_history_sessions'] = sum(day.isoformat() in history for day in expected)
            required = ('advancing_pct', 'limit_up_pct', 'limit_down_pct')
            complete = (len(expected) == self.policy['historySessions'] and
                        all(day.isoformat() in history and all(key in history[day.isoformat()] for key in required) for day in expected)
                        and all(key in features for key in required))
            out['status'] = 'insufficient'
            if complete and (now - at).total_seconds() <= self.policy['maxSourceAgeSeconds']:
                # Equal votes of three empirical ranks, with downturn direction inverted.
                ranks = []
                for key in required:
                    values = [history[day.isoformat()][key] for day in expected]
                    value = features[key]
                    rank = 100 * (sum(item < value for item in values) + .5 * sum(item == value for item in values)) / len(values)
                    ranks.append(100 - rank if key == 'limit_down_pct' else rank)
                score = mean(ranks)
                regime = 'weak' if score < self.policy['lowPercentile'] else 'hot' if score > self.policy['highPercentile'] else 'normal'
                out.update(score=round(score, 6), status='observed', regime=regime,
                           exposureMultiplier=self.policy['weakExposure'] if regime == 'weak' else self.policy['hotExposure'] if regime == 'hot' else 1.)
            else:
                out['gaps'].append('同刻历史不足或当前快照已过期，市场状态保持未知')
            out['emotionDiagnostics'] = _emotion_diagnostics(features, history, expected, self.policy, now, at, slot)
            # Digest uses raw features, before history-dependent derived diagnostics.
            db.execute('INSERT OR IGNORE INTO observations VALUES(?,?,?,?,?,?,?)',
                       (digest, at.isoformat(), first_received, now.date().isoformat(), slot, int(is_close),
                        json.dumps(packet, ensure_ascii=False, allow_nan=False)))
        out['gaps'] = list(dict.fromkeys(out['gaps']))
        return out
