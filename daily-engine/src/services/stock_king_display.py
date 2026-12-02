"""Durable local-picks display reconciled with completed scan history."""
from __future__ import annotations

import json
import hashlib
import logging
import math
import os
import re
import tempfile
import threading
from collections import OrderedDict
from copy import deepcopy
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

from src.services.stock_king_publications import PicksPublications, missing_publication, published_count, RECORDS_VERSION

from src.services.stock_king_service import (
    STOCK_KING_METHODOLOGY_VERSION,
    STOCK_KING_SCHEMA_VERSION,
)

_display_lock = threading.RLock()
# Cache only the UI projection, never a second in-memory copy of a full scan.
# Each entry is invalidated by the immutable snapshot file's stat identity.
_display_cache: OrderedDict[str, tuple[tuple[int, ...], dict[str, Any]]] = OrderedDict()
_history_checked: dict[tuple[str, str], dict[tuple[Any, ...], datetime | None]] = {}
_MAX_HISTORY_READS = 2
_PROJECTION_VERSION = 1
logger = logging.getLogger(__name__)
_SCAN_MODES = tuple(f"king_{slot}" for slot in ("live", "0920", "0922", "0925", "0940", "0955", "1030", "1455"))
_SHANGHAI_TZ = timezone(timedelta(hours=8))
_VALID_STATUSES = {
    "completed_observations", "no_candidates_with_coverage_limits",
    "completed", "no_qualified_signal",
}
_DAILY_OBSERVATION_MODES = {"daily_observation", "mixed_intraday_and_daily_observation"}


def _generated_at(run: dict[str, Any]) -> datetime:
    """Compare completion times across UTC, offset and legacy local timestamps."""
    for key in ("generatedAt", "as_of", "cutoff_at"):
        try:
            stamp = datetime.fromisoformat(run.get(key) or "")
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=_SHANGHAI_TZ)
            return stamp.astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError):
            continue
    return datetime.min.replace(tzinfo=timezone.utc)


def display_counts(run: dict[str, Any]) -> dict[str, Any]:
    """Count frozen selections, keeping execution and research meanings separate."""
    def codes(key):
        return {str(row.get("code")).split(".")[0].strip() for row in run.get(key) or []
                if isinstance(row, dict) and row.get("code") and (key != "candidates" or not (
                    row.get("observationOnly") is True or row.get("status") == "daily_observation"))}
    trade, watch, continuation = (codes(key) for key in
                                  ("candidates", "nextDayWatchlist", "nextDayContinuationWatchlist"))
    opportunities = {row.get('code') for row in (run.get('opportunityChannels') or {}).get('recommendations') or []
                     if isinstance(row, dict) and row.get('code')}
    return {
        "displayRunId": run.get("run_id") or run.get("runId"),
        "tradeCandidateCount": len(trade),
        "opportunityRecommendationCount": len(opportunities),
        "dailyCandidateCount": len(trade) if run.get("primarySelectionMode") == "daily_conditional"
            else len(codes("dailyCandidates")) if run.get("primarySelectionMode") in _DAILY_OBSERVATION_MODES else 0,
        "dailyObservationCount": len(codes("dailyCandidates")) if run.get("primarySelectionMode") in _DAILY_OBSERVATION_MODES else 0,
        "nextDayCandidateCount": len(watch),
        "continuationCandidateCount": len(continuation),
        "premarketCandidateCount": len(codes("premarketCandidates")),
        # Preserve legacy counters as recorded; under the primary-admission
        # contract, research observations never inflate recommendation counts.
        "savedRecommendationCount": len(trade) if (run.get('recommendationPolicy')
            or run.get("primarySelectionMode") in _DAILY_OBSERVATION_MODES | {"daily_conditional"}) else len(trade | watch),
    }


_IDENTITY_FIELDS = ("code", "name", "symbol", "stock_code", "symbol_code", "stock_name", "ts_code")
_QUOTE_FIELDS = frozenset("""code name price pre_close previous_close open open_price high low
    change_pct amount volume turnover_rate volume_ratio source source_time provider_timestamp
    as_of fetched_at status fresh is_fresh stale suspended limit_up limit_down bid ask bid1 ask1
    bid_price ask_price quote_status market trading_status""".split())
_RAW_FIELDS = frozenset("""rawMinuteEvidence rawMinuteEvidenceSeries rawMinuteData rawEvidence
    cumulativeSeries minuteSeries dailyHistory minuteHistory history bars raw providerPayload
    rawResponse rawPayload verification_sources market_quote flowAmountWindows""".split())
_OPPORTUNITY_ROW_FIELDS = frozenset(_IDENTITY_FIELDS) | frozenset("""price referencePrice currentChange
    source sourceTime source_time quote ruleRecommendation formalEligible trainingEligible
    training_eligible executable rank opportunity status""".split())
_INSUFFICIENT_FIELDS = frozenset(_IDENTITY_FIELDS) | frozenset("""price referencePrice currentChange
    quote source sourceTime status stateLabel strategyBranch modelBranch model scoreVersion
    recommendationLogicVersion selectionReasons riskReasons risks evidenceGaps evidenceChecks
    historicalCoverageDays baselineHistoryDays baselineEvidence entryPlan triggers invalidations
    noChase horizon data_quality thesis tierReasons tier_reasons scoreMeaning primaryAdmission
    triggerConditions upgradeConditions invalidationConditions expectedHoldingRange""".split())


def _without_raw(value: Any) -> Any:
    """Remove transport/archive material while retaining saved display facts."""
    if isinstance(value, dict):
        return {key: _without_raw(item) for key, item in value.items() if key not in _RAW_FIELDS}
    if isinstance(value, list):
        return [_without_raw(item) for item in value]
    return value


def _display_pick(pick: Any, *, opportunity: bool = False, summary: bool = False) -> Any:
    if not isinstance(pick, dict):
        return pick
    allowed = _OPPORTUNITY_ROW_FIELDS if opportunity else _INSUFFICIENT_FIELDS if summary else None
    shown = {key: _without_raw(value) for key, value in pick.items()
             if (allowed is None or key in allowed) and key not in _RAW_FIELDS}
    if isinstance(pick.get("quote"), dict):
        shown["quote"] = {key: value for key, value in pick["quote"].items()
                          if key in _QUOTE_FIELDS and not isinstance(value, (dict, list))}
        public = pick['quote'].get('public_quote_metadata')
        if isinstance(public, dict) and 'status' in public:
            shown['quote']['public_quote_metadata'] = {'status': public['status']}
    if summary:
        shown["displayEvidenceMode"] = "summary"
        if isinstance(pick.get('primaryAdmission'), dict):
            shown['primaryAdmission'] = {key: pick['primaryAdmission'][key]
                for key in ('eligible', 'reasons', 'missingReasons') if key in pick['primaryAdmission']}
        baseline = pick.get("baselineEvidence")
        if isinstance(baseline, dict):
            shown["baselineEvidence"] = {key: baseline[key] for key in
                ("historyDays", "missingHistoryDates", "baselineSource") if key in baseline}
    return shown


def _latest_screen_quote(code, copies, published):
    from src.services.yao_scout.limit_entry import assess_limit_entry
    from src.services.yao_scout.theme_rotation import _at, _number

    latest = None
    quotes = []
    for quote in copies:
        stamp = _at(quote.get('provider_timestamp') or quote.get('source_time'))
        if not (stamp and published and stamp <= published):
            continue
        if latest is None or stamp > latest:
            latest, quotes = stamp, []
        if stamp == latest and quote not in quotes:
            quotes.append(quote)
    assessed = [(quote, assess_limit_entry(code, quote, published)) for quote in quotes]
    facts = {(entry['status'], entry['price'], entry['sessionHigh'], entry['limitUp'],
              _number(quote.get('pre_close', quote.get('previous_close')))) for quote, entry in assessed}
    if not facts:
        return {}, {'status': 'unavailable', 'eligible': False}
    if len(facts) > 1:
        return {}, {'status': 'conflicting', 'eligible': False}
    # Concurrent sources can carry books with different clocks. Report only
    # the latest validated book, provided peers with that clock agree.
    book_at = max((_at(entry['bookSourceTime']) for _, entry in assessed if entry['bookSourceTime']), default=None)
    current = [(quote, entry) for quote, entry in assessed if _at(entry['bookSourceTime']) == book_at]
    if len({(entry['askPrice'], entry['askVolumeShares']) for _, entry in current}) > 1:
        return {}, {'status': 'conflicting', 'eligible': False}
    return current[0]


def _custom_screen(run, published):
    """Project the full same-scan research universe once per saved display snapshot."""
    from src.services.yao_scout.theme_rotation import _at, _number

    channels = run.get('opportunityChannels') or {}
    watches = {row['code']: row for row in run.get('nextDayWatchlist') or []
               if isinstance(row, dict) and row.get('code')
               and not (run.get('nextDayResearch') or {}).get('retrospectiveProjection')}
    formal = {row['code'] for row in run.get('candidates') or [] if isinstance(row, dict)
              and row.get('code') and not row.get('observationOnly') and row.get('status') != 'daily_observation'}
    opportunities = {row['code'] for row in channels.get('recommendations') or []
                     if isinstance(row, dict) and row.get('code')}
    records = {}
    quotes = {}
    collections = [list(watches.values()), channels.get('recommendations'), run.get('candidates'),
                   run.get('controls'), run.get('precisionResearch'), run.get('evidenceInsufficient'),
                   run.get('windvanes'), run.get('dailyObservationResearch'), run.get('dailyAttackWatchlist'),
                   run.get('precisionWatchlist'), run.get('nextDayContinuationWatchlist'), run.get('dailyCandidates'),
                   channels.get('researchCandidates'), channels.get('observations')]
    for key in ('profileCandidates', 'dailyProfileCandidates'):
        collections.extend((run.get(key) or {}).values())
    for collection in collections:
        for row in collection or []:
            if not isinstance(row, dict) or not isinstance(row.get('code'), str):
                continue
            code = row['code']
            records.setdefault(code, row)
            quote = row.get('quote')
            if isinstance(quote, dict) and quote:
                quotes.setdefault(code, []).append(quote)
    for code, quote in (run.get('dailyObservationQuotes') or {}).items():
        if isinstance(quote, dict) and quote:
            quotes.setdefault(code, []).append(quote)
    if not quotes and 'dailyObservationQuotes' not in run:
        # Older summary-only payloads contain names but no recoverable quote universe.
        return None
    members = {}
    for theme in (run.get('themeBoard') or {}).get('themes') or []:
        stamp = _at(theme.get('sourceTime'))
        if not (theme.get('membershipEligible') and theme.get('name') and stamp
                and published and stamp.date() == published.date() and stamp <= published):
            continue
        for code in theme.get('memberCodes') or []:
            if code in quotes:
                members.setdefault(code, []).append(theme['name'])
    rows, excluded = [], {}
    for code in sorted(quotes.keys() | records.keys()):
        record = records.get(code, {})
        quote, evidence = _latest_screen_quote(code, quotes.get(code, []), published)
        if not evidence['eligible']:
            status = evidence['status']
            excluded[status] = excluded.get(status, 0) + 1
            continue
        signal = (watches.get(code) or {}).get('nextDaySignal') or {}
        selected = bool(signal.get('queue') == 'first_board' and signal.get('selected') is True
                        and signal.get('touchedLimitToday') is False
                        and signal.get('referencePrice') == evidence['price']
                        and _at(signal.get('sourceTime')) == _at(evidence['sourceTime']))
        reasons = (signal.get('branches') if selected else record.get('selectionReasons')) or []
        previous = _number(quote.get('pre_close') or quote.get('previous_close'))
        rows.append({'code': code, 'name': record.get('name') or quote.get('name') or code,
            'price': evidence['price'], 'changePct': round((evidence['price']/previous-1)*100, 4),
            'headroomPct': round((evidence['limitUp']/evidence['price']-1)*100, 4),
            'limitEntry': evidence, 'themes': list(dict.fromkeys(members.get(code, []))),
            'firstBoardSelected': selected, 'formalSelected': code in formal,
            'opportunitySelected': code in opportunities,
            'reasons': [reason for reason in reasons if isinstance(reason, str)][:2]})
    rows.sort(key=lambda row: (not row['firstBoardSelected'], not row['opportunitySelected'],
                               not row['formalSelected'], (watches.get(row['code']) or {}).get('rank') or 999, row['code']))
    return {'asOf': published.isoformat() if published else None,
            'rows': rows, 'checkedCount': len(records.keys() | quotes.keys()), 'eligibleCount': len(rows),
            'excludedCounts': excluded, 'scope': '仅含本轮冻结的研究股票和日线观察报价，按代码去重；已核验当日未触板且卖一有量。'}


def _display_response(payload: dict[str, Any]) -> dict[str, Any]:
    """Project display facts; the complete frozen evidence stays in the archive."""
    run = payload.get("adaptive")
    if not isinstance(run, dict):
        return payload
    # Old snapshots froze the full same-scan quote before the UI started
    # retaining limit evidence. Match all four identifying facts before using it.
    from src.services.yao_scout.limit_entry import assess_limit_entry
    from src.services.yao_scout.theme_rotation import _at
    published = _at(run.get('generatedAt') or run.get('as_of') or run.get('generated_at'))
    omitted = {"controls", "windvanes", "morningResearch", "dailyObservationResearch",
               "dailyObservationQuotes", "themeResearchUniverse", "strategyMarketEvidence"}
    shown = {key: value for key, value in run.items() if key not in omitted}
    screen = _custom_screen(run, published)
    if screen is not None:
        shown['customScreen'] = screen
    brief = run.get('marketBrief')
    if (isinstance(brief, dict) and published
            and any(isinstance(row, dict) and not row.get('limitEntry') for row in brief.get('focusStocks') or [])):
        evidence = {code: [quote] for code, quote in (run.get('dailyObservationQuotes') or {}).items()
                    if isinstance(quote, dict)}
        for item in run.get('controls') or []:
            quote = item.get('quote') if isinstance(item, dict) else None
            if isinstance(quote, dict):
                evidence.setdefault(item.get('code'), []).append(quote)
        focus = []
        for row in brief.get('focusStocks') or []:
            if not isinstance(row, dict):
                continue
            code, stamp = row.get('code'), _at(row.get('sourceTime'))
            if stamp and not row.get('limitEntry'):
                for quote in evidence.get(code, []):
                    if (quote.get('code') == code and quote.get('price') == row.get('price')
                            and quote.get('source') == row.get('source')
                            and _at(quote.get('provider_timestamp') or quote.get('source_time')) == stamp):
                        row = {**row, 'limitEntry': assess_limit_entry(code, quote, published)}
                        break
            focus.append(row)
        shown['marketBrief'] = {**brief, 'focusStocks': focus}
    if isinstance(run.get('themeBoard'), dict):
        board = run['themeBoard']
        shown['themeBoard'] = {key: value for key, value in board.items() if key not in {'themes', 'peerGroups'}}
        shown['themeBoard']['themes'] = [{key: value for key, value in theme.items()
            if key not in {'memberQuotes', 'memberCodes'}} for theme in board.get('themes', [])]
    if isinstance(run.get('opportunityChannels'), dict):
        channels = run['opportunityChannels']
        shown['opportunityChannels'] = {key: _without_raw(value) for key, value in channels.items()
                                        if key not in {'researchCandidates', 'recommendations', 'observations'}}
        for key in ('recommendations', 'observations'):
            if isinstance(channels.get(key), list):
                shown['opportunityChannels'][key] = [_display_pick(row, opportunity=True) for row in channels[key]]
    if isinstance(run.get('evidenceInsufficient'), list):
        shown['evidenceInsufficient'] = [_display_pick(row, summary=True) for row in run['evidenceInsufficient']]
    for key in ('candidates', 'dailyCandidates', 'dailyAttackWatchlist', 'premarketCandidates',
                'nextDayWatchlist', 'nextDayContinuationWatchlist', 'invalidatedCandidates'):
        if isinstance(run.get(key), list):
            shown[key] = [_display_pick(row) for row in run[key]]
            if key == 'nextDayWatchlist' and published:
                for original, row in zip(run[key], shown[key]):
                    signal = row.get('nextDaySignal') if isinstance(row, dict) else None
                    if not isinstance(signal, dict) or signal.get('queue') != 'first_board' or signal.get('limitEntry'):
                        continue
                    quote = original.get('quote') or {}
                    stamp = _at(signal.get('sourceTime'))
                    if (isinstance(quote, dict) and stamp and signal.get('referencePrice') == quote.get('price')
                            and stamp == _at(quote.get('provider_timestamp') or quote.get('source_time'))):
                        signal['limitEntry'] = assess_limit_entry(row.get('code'), quote, published)
    for key in ('profileCandidates', 'dailyProfileCandidates'):
        if isinstance(run.get(key), dict):
            shown[key] = {profile: [_display_pick(row) for row in picks] if isinstance(picks, list) else picks
                          for profile, picks in run[key].items()}
    if isinstance(run.get("precisionWatchlist"), list):
        shown["precisionWatchlist"] = []
        for pick in run["precisionWatchlist"]:
            if not isinstance(pick, dict):
                continue
            item = {key: pick[key] for key in _IDENTITY_FIELDS if key in pick}
            profiles = (pick.get("precisionDecision") or {}).get("profiles") or {}
            item["precisionDecision"] = {"profiles": {
                profile: {key: value[key] for key in ("entryEligible", "reasons") if key in value}
                for profile, value in profiles.items() if isinstance(value, dict)
            }}
            shown["precisionWatchlist"].append(item)
    return {**payload, "adaptive": shown, "displayEvidenceMode": "summary"}


def publish_picks(root, run, *, screen=None, reason='scan', persist=None, current_only=False):
    from src.services.yao_scout.potential_picks import select_potential_picks
    def make_items():
        selection = run.get('strategySelection')
        if isinstance(selection, dict):
            return deepcopy(selection['items'])
        frozen_screen = screen if screen is not None else _custom_screen(run, _generated_at(run).astimezone(_SHANGHAI_TZ))
        return select_potential_picks(run, frozen_screen)
    return PicksPublications(root).publish(run, make_items, reason=reason, persist=persist, current_only=current_only)


def _daily_assessment_valid(run: dict[str, Any], *, historical: bool = False) -> bool:
    """Validate at publication; opening an old saved result never refreshes it."""
    from src.services.yao_scout.daily_primary import TASK_ID, VERSION
    from src.services.yao_scout.daily_opportunities import is_market_open
    from src.services.yao_scout.premarket import previous_session

    assessment = run.get("dailyAssessment")
    if not isinstance(assessment, dict):
        return False
    # Frozen daily scans retain their own evidence and version after an upgrade.
    # Only history reads accept that known contract; new publications use VERSION.
    versions = {VERSION, "king-daily-primary-v2", "king-daily-primary-v3", "king-daily-primary-v4"} if historical else {VERSION}
    statuses = {"completed", "no_daily_candidates"}
    if run.get("primarySelectionMode") in _DAILY_OBSERVATION_MODES:
        statuses.add("completed_observations")

    def period(stamp):
        clock = stamp.time().replace(tzinfo=None)
        return ("morning" if time(9, 30) <= clock <= time(11, 30) else
                "afternoon" if time(13) <= clock < time(14, 57) else None)

    try:
        decision = datetime.fromisoformat(assessment.get("asOf") or "")
        if decision.tzinfo is None:
            return False
        decision = decision.astimezone(_SHANGHAI_TZ)
        generated = _generated_at(run).astimezone(_SHANGHAI_TZ)
        daily, quotes, count = (assessment.get(key) for key in
                                ("dailyUsableCount", "quoteUsableCount", "count"))
        return bool((run.get("primaryObjective") == TASK_ID or run.get("primarySelectionMode") in _DAILY_OBSERVATION_MODES)
            and assessment.get("version") in versions and assessment.get("taskId") == TASK_ID
            and assessment.get("status") in statuses
            and assessment.get("minuteDataRequired") is False
            and all(type(value) is int for value in (daily, quotes, count))
            and daily >= quotes > 0 and 0 <= count <= quotes
            and decision.date() == generated.date()
            and 0 <= (generated-decision).total_seconds() <= 300
            and period(decision) and period(decision) == period(generated)
            and is_market_open("cn", decision.date())
            and assessment.get("baselineAsOf") == previous_session(decision).isoformat())
    except (TypeError, ValueError, OverflowError):
        return False


def _refreshed_daily_observation(run: dict[str, Any], *, historical: bool = False) -> bool:
    """Old directory rank fields cannot veto independently refreshed research.

    This exception never admits formal candidates, including alternate profiles.
    The stale flag remains true in the saved evidence; only its scope changes.
    """
    quality = run.get("dataQuality") or run.get("data_quality") or {}
    selection = quality.get("selectionInputFreshness") or {}
    coverage = quality.get("quote_coverage") or {}
    profiles = run.get("profileCandidates") or {}
    if not all(isinstance(value, dict) for value in (selection, coverage, profiles)):
        return False
    snapshot, ranked, directory_only, requested, fresh = (
        quality.get("snapshot_count"), selection.get("freshRankedCount"),
        selection.get("directoryOnlyCount"), coverage.get("requested"), coverage.get("fresh"))
    return bool(run.get("primarySelectionMode") in _DAILY_OBSERVATION_MODES
        and run.get("candidates") == []
        and all(isinstance(rows, list) and not rows for rows in profiles.values())
        and quality.get("directory_complete") is True
        and quality.get("selection_fields_stale") is True
        and selection.get("version") == "fresh-selection-inputs-v1"
        and selection.get("rebuiltAfterWholeMarketQuotes") is True
        and all(type(value) is int for value in (snapshot, ranked, directory_only, requested, fresh))
        and snapshot >= ranked > 0 and directory_only >= 0
        and ranked + directory_only <= snapshot and 0 < fresh <= requested
        and _daily_assessment_valid(run, historical=historical))


def _daily_refresh_error(run: dict[str, Any]) -> str:
    """Explain the failed evidence gate, rather than implying a scan is pending."""
    quality = run.get("dataQuality") or run.get("data_quality") or {}
    assessment = run.get("dailyAssessment") or {}
    coverage = quality.get("quote_coverage") or {}
    if quality.get("snapshot_count") == 0:
        reason = "全市场股票目录为空"
    elif assessment.get('status') == 'outside_continuous_trading_window':
        reason = '当前时段的潜力参考价与趋势条件未同时通过核验'
    elif not isinstance(assessment, dict) or not assessment:
        reason = "本轮日线评估记录缺失"
    elif not _daily_assessment_valid(run):
        if type(assessment.get("dailyUsableCount")) is int and assessment["dailyUsableCount"] <= 0:
            reason = "本轮可用日线为0"
        elif type(assessment.get("quoteUsableCount")) is int and assessment["quoteUsableCount"] <= 0:
            reason = "本轮日线与当日报价核验通过数为0"
        else:
            reason = "本轮日线评估的版本、数据计数、基准交易日或时段校验未通过"
    elif coverage.get("requested", 0) > 0 and not coverage.get("fresh", 0):
        reason = "本轮全部实时报价缺失或过期"
    elif quality.get("stale"):
        if quality.get("directory_complete") is not True:
            reason = "初筛快照已过期，股票目录完整性尚未核验"
        elif run.get("candidates") or any((run.get("profileCandidates") or {}).values()):
            reason = "初筛快照已过期，日线观察核验不能代替正式候选校验"
        else:
            reason = "初筛快照已过期，当轮新鲜筛选输入或报价覆盖核验未通过"
    else:
        reason = "本轮日线结果状态或结构未通过展示校验"
    return reason + "；已保留上次结果"


def _opportunity_versions(*, historical: bool = False) -> set[str]:
    """Known frozen contracts survive upgrades; fresh publications use current rules."""
    from src.services.yao_scout.opportunity_channels import VERSION
    from src.services.yao_scout.theme_opportunities import VERSION as THEME_VERSION
    current = {VERSION, THEME_VERSION}
    return current | {'opportunity-em-20261028-v1', 'opportunity-em-20261029-v2'} if historical else current


def _opportunity_assessment_valid(run: dict[str, Any], *, historical: bool = False) -> bool:
    from src.services.yao_scout.daily_opportunities import quote_check
    packet = run.get('opportunityChannels') or {}
    if not isinstance(packet, dict):
        return False
    rows = packet.get('recommendations')
    version = packet.get('version')
    if version not in _opportunity_versions(historical=historical) or not isinstance(rows, list) or len(rows) > 5:
        return False
    accepted_grades = {'E-A', 'M-A'} if version in {
        'opportunity-em-20261028-v1', 'opportunity-em-20261029-v2'} else {'F-A'}
    published = _generated_at(run).astimezone(_SHANGHAI_TZ)
    try:
        assessed = datetime.fromisoformat(packet.get('asOf') or '')
        if not assessed.tzinfo or not 0 <= (published-assessed).total_seconds() <= 30:
            return False
        if not rows:
            # A real completed empty assessment replaces yesterday's picks.
            # A label/count alone cannot turn a source outage into "no picks".
            research = packet.get('researchCandidates')
            observations = packet.get('observations')
            diagnostics = packet.get('diagnostics') or {}
            if (not isinstance(research, list) or not research or not isinstance(observations, list)
                    or not isinstance(diagnostics, dict)
                    or (packet.get('policy') or {}).get('version') != version
                    or any(type(diagnostics.get(key)) is not int for key in
                           ('researchedCount', 'recommendationCount', 'observationCount'))
                    or diagnostics['researchedCount'] != len(research)
                    or diagnostics['recommendationCount'] != 0
                    or diagnostics['observationCount'] != len(observations)
                    or len(observations) != len(research)):
                return False
            seen, evidence_count = set(), 0
            for row in research:
                if not isinstance(row, dict) or not row.get('code') or row['code'] in seen:
                    return False
                seen.add(row['code'])
                opportunity = row.get('opportunity') or {}
                if (opportunity.get('version') != version or row.get('ruleRecommendation') is not False
                        or opportunity.get('grade') not in accepted_grades | {'B', 'C'}
                        or opportunity.get('detectedAt') != packet.get('asOf')):
                    return False
                sources, metrics = opportunity.get('sourceEvidence') or {}, opportunity.get('metrics') or {}
                try:
                    minute = datetime.fromisoformat(sources.get('minuteAsOf') or '')
                    fresh_minute = bool(minute.tzinfo and 0 <= (assessed-minute).total_seconds() < 300
                                        and minute.astimezone(_SHANGHAI_TZ).date() == assessed.astimezone(_SHANGHAI_TZ).date())
                except (TypeError, ValueError, OverflowError):
                    fresh_minute = False
                has_change = any(type(metrics.get(key)) in (float, int) and math.isfinite(metrics[key])
                                 for key in ('r1_pct', 'r3_pct', 'r5_pct', 'r15_pct', 'netReturn30mPct', 'pathEfficiency30m'))
                if (fresh_minute and sources.get('minuteSource') and has_change
                        and not quote_check(row.get('quote') or {}, row['code'], published)):
                    evidence_count += 1
            return evidence_count > 0
        return all(isinstance(row, dict) and row.get('ruleRecommendation') is True
            and (row.get('opportunity') or {}).get('version') == version
            and (row.get('opportunity') or {}).get('grade') in accepted_grades
            and not (row.get('opportunity') or {}).get('hardVetoes')
            and ((row.get('opportunity') or {}).get('buyWindow') or {}).get('status') == 'observed'
            and (version != 'opportunity-theme-20261113-v1' or (
                ((row.get('opportunity') or {}).get('theme') or {}).get('selected') is True
                and ((row.get('opportunity') or {}).get('theme') or {}).get('coreEligible') is True))
            and not quote_check(row.get('quote') or {}, row.get('code'), published) for row in rows)
    except (AttributeError, ValueError, TypeError, OverflowError):
        return False


def _opportunity_header_valid(row: dict[str, Any], *, historical: bool = False) -> bool:
    """Select a small independent-assessment header for full-result validation."""
    marker = row.get('opportunity_assessment') or {}
    run = row.get('result') or {}
    if not all(isinstance(value, dict) for value in (marker, run)):
        return False
    diagnostics = marker.get('diagnostics') or {}
    if not isinstance(diagnostics, dict):
        return False
    count, rows, selected = (diagnostics.get('researchedCount'), marker.get('researchRowCount'),
                             row.get('opportunity_recommendation_count'))
    try:
        at = datetime.fromisoformat(marker.get('asOf') or '')
        return bool(run.get('status') in _VALID_STATUSES
            and marker.get('version') in _opportunity_versions(historical=historical)
            and marker.get('policyVersion') == marker.get('version') and at.tzinfo
            and 0 <= (_generated_at(run)-at).total_seconds() <= 30
            and all(type(value) is int for value in (count, rows, selected)) and count == rows > 0
            and type(diagnostics.get('recommendationCount')) is int
            and diagnostics['recommendationCount'] == selected and 0 <= selected <= 5)
    except (TypeError, ValueError, OverflowError):
        return False


def _market_brief_valid(run: dict[str, Any], *, historical: bool = False) -> bool:
    """Admit independently sourced watch ideas, never repair formal eligibility.

    Check every clock against the original publication, so reopening a frozen
    result does not silently refresh it. Session-close references remain watch
    evidence even when intraday minute/flow assessment is unavailable.
    """
    from src.services.yao_scout.daily_opportunities import is_market_open
    from src.services.yao_scout.premarket import previous_session
    from src.services.yao_scout.theme_rotation import _invalid_quote_evidence

    def stamp(value):
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError('source timestamp requires an offset')
        return parsed.astimezone(_SHANGHAI_TZ)

    def named(value):
        return isinstance(value, str) and bool(value.strip())

    def positive(value):
        return type(value) in (int, float) and math.isfinite(value) and value > 0

    brief = run.get('marketBrief')
    if not isinstance(brief, dict) or brief.get('version') != 'market-brief-v1' or brief.get('status') != 'observed':
        return False
    profiles = run.get('profileCandidates', {})
    if (run.get('candidates') != [] or not isinstance(profiles, dict)
            or any(not isinstance(rows, list) or rows for rows in profiles.values())):
        return False
    mainlines, stocks = brief.get('mainlines'), brief.get('focusStocks')
    if (not isinstance(mainlines, list) or not 1 <= len(mainlines) <= 3
            or not isinstance(stocks, list) or not 1 <= len(stocks) <= 5):
        return False
    packet = run.get('opportunityChannels')
    if packet is not None and (not isinstance(packet, dict)
            or packet.get('version') not in _opportunity_versions(historical=historical)
            or not isinstance(packet.get('recommendations'), list)):
        return False
    recommendations = (packet or {}).get('recommendations') or []
    if recommendations and not _opportunity_assessment_valid(run, historical=historical):
        return False
    recommended = {row.get('code'): row for row in recommendations}
    try:
        published = stamp(run.get('generatedAt') or run.get('as_of') or run.get('cutoff_at'))
        assessed = stamp(brief.get('asOf'))
        if (assessed.date() != published.date() or not 0 <= (published-assessed).total_seconds() <= 30
                or not is_market_open('cn', published.date())):
            return False
        previous = previous_session(assessed).isoformat()
        today = assessed.date().isoformat()
        themes = {}
        for index, theme in enumerate(mainlines, 1):
            if not isinstance(theme, dict):
                return False
            identity, event_day = theme.get('id'), theme.get('eventDate')
            event_at = stamp(theme.get('eventSourceTime'))
            coverage, leaders = theme.get('quoteCoverage'), theme.get('leaders')
            if (not named(identity) or identity in themes or not named(theme.get('name'))
                    or not named(theme.get('source')) or not named(theme.get('catalyst'))
                    or type(theme.get('rank')) is not int or theme['rank'] != index
                    or event_day not in {today, previous} or event_at.date().isoformat() > event_day
                    or not 0 <= (assessed-event_at).total_seconds() <= 7*86400
                    or theme.get('status') != ('current_event' if event_day == today else 'continuation')
                    or not isinstance(coverage, dict)
                    or any(type(coverage.get(key)) is not int for key in ('validCount', 'expectedCount'))
                    or not 0 < coverage['validCount'] <= coverage['expectedCount']
                    or not isinstance(leaders, list) or not leaders
                    or any(not isinstance(code, str) or not re.fullmatch(r'(?:600|601|603|605|000|001|002|003)\d{3}', code) for code in leaders)):
                return False
            themes[identity] = theme
        seen = set()
        for row in stocks:
            if not isinstance(row, dict):
                return False
            code = row.get('code')
            theme = themes.get(row.get('themeId'))
            source_at = stamp(row.get('sourceTime'))
            age, clock, source_clock = (assessed-source_at).total_seconds(), assessed.time(), source_at.time()
            session_reference = (time(11, 30) <= clock < time(13) and time(11, 27) <= source_clock <= clock
                or clock >= time(15) and time(14, 57) <= source_clock <= time(15, 5))
            live = (0 <= age <= 300 and (time(9, 30) <= clock < time(11, 30) or time(13) <= clock < time(15))
                    and (time(9, 30) <= source_clock < time(11, 30) or time(13) <= source_clock < time(15)))
            if (not isinstance(code, str) or code in seen or not theme or code not in theme['leaders']
                    or not named(row.get('name')) or re.search(r'ST|退|整理|停牌', row['name'], re.I)
                    or row.get('themeName') != theme['name'] or not named(row.get('reason'))
                    or row.get('eventDate') != theme['eventDate'] or row.get('eventSourceTime') != theme['eventSourceTime']
                    or not positive(row.get('price')) or not positive(row.get('changePct')) or _invalid_quote_evidence(row)
                    or not named(row.get('source')) or source_at.date() != assessed.date() or age < 0
                    or row.get('executable') is not False or row.get('trainingEligible') is True
                    or row.get('quoteFreshness') not in {'live', 'session_reference'}
                    or (row['quoteFreshness'] == 'live' and not live)
                    or (row['quoteFreshness'] == 'session_reference' and not session_reference)):
                return False
            seen.add(code)
            if row.get('status') == 'watch':
                if row.get('ruleRecommendation') is not False:
                    return False
            elif row.get('status') == 'conditions_met':
                original = recommended.get(code)
                if (row.get('ruleRecommendation') is not True or not original or not live or age > 30
                        or row['quoteFreshness'] != 'live'
                        or (original.get('opportunity') or {}).get('failedConditions')
                        or not (time(9, 30) <= clock < time(11, 30) or time(13) <= clock < time(15))
                        or row['price'] != (original.get('quote') or {}).get('price')):
                    return False
            else:
                return False
        return True
    except (AttributeError, TypeError, ValueError, OverflowError):
        return False


def displayable_run(run: Any, *, historical: bool = False) -> bool:
    """A source outage is not an empty selection. Old snapshots do not expire here."""
    if not isinstance(run, dict) or run.get("status") not in _VALID_STATUSES:
        return False
    if (run.get('publishedPicks') or {}).get('status') == 'superseded':
        return False
    if run.get("scanSlot") in {"review", "weekly"}:
        return False
    if not isinstance(run.get("candidates"), list):
        return False
    opportunity = run.get('opportunityChannels')
    if opportunity is not None and (not isinstance(opportunity, dict)
            or opportunity.get('version') not in _opportunity_versions(historical=historical)):
        # A valid daily branch cannot publish an unsupported or old opportunity
        # contract as a new result. Historical reads retain the recorded version.
        return False
    if run.get('scanSlot') == '0925' or run.get('auctionAssessment'):
        from src.services.yao_scout.opening_auction import displayable_auction
        return displayable_auction(run)
    selection = run.get('strategySelection')
    if isinstance(selection, dict) and isinstance(selection.get('items'), list):
        publication = run.get('publishedPicks') or {}
        heat_watch = selection.get('heatWatch')
        has_watch = (isinstance(heat_watch, list) and bool(heat_watch)
                     and all(isinstance(item, dict) and item.get('code') and item.get('source')
                             and item.get('sourceTime') and item.get('reasons') for item in heat_watch))
        if (selection.get('sourceRunId') == (run.get('run_id') or run.get('runId'))
                and selection.get('sourceTime') == (run.get('generatedAt') or run.get('as_of'))
                and isinstance(selection.get('ruleSnapshots'), list)
                and len(selection['items']) <= 5
                and (run.get('dataQuality') or {}).get('snapshot_count', 0) > 0
                and ((not historical and (bool(selection['items']) or has_watch)) or (historical
                    and publication.get('status') == 'published' and publication.get('items') == selection['items']
                    and (not has_watch or heat_watch == publication.get('heatWatch'))))):
            return True
    if run.get('potentialAssessment'):
        from src.services.yao_scout.potential_picks import reference_assessment_valid
        if reference_assessment_valid(run, historical=historical):
            return True
    if run.get('marketBrief') is not None:
        # Independent watch evidence cannot launder a damaged formal list.
        if opportunity is not None and (not isinstance(opportunity.get('recommendations'), list)
                or (opportunity['recommendations'] and not _opportunity_assessment_valid(run, historical=historical))):
            return False
        if opportunity and opportunity['recommendations']:
            from src.services.yao_scout.theme_rotation import _invalid_quote_evidence
            if any((row.get('opportunity') or {}).get('failedConditions') or _invalid_quote_evidence(row.get('quote'))
                   for row in opportunity['recommendations']):
                return False
        if _market_brief_valid(run, historical=historical):
            return True
    quality = run.get("dataQuality") or run.get("data_quality") or {}
    if run.get('premarketAssessment'):
        # A validated previous-session plan can be saved before trades/minutes
        # exist. Merely labelling a broken intraday scan "premarket" cannot
        # bypass its normal source/coverage checks.
        from src.services.yao_scout.premarket import VERSION, opening_phase, previous_session
        assessment = run['premarketAssessment']
        try:
            decision = datetime.fromisoformat(assessment.get('decisionAt') or '')
            generated = _generated_at(run).astimezone(_SHANGHAI_TZ)
            expires = datetime.fromisoformat(assessment.get('expiresAt') or '')
            return bool(assessment.get('version') == VERSION and decision.tzinfo and expires.tzinfo
                and opening_phase(decision) and decision <= generated < expires
                and expires.astimezone(_SHANGHAI_TZ).time() == time(9, 35)
                and expires.astimezone(_SHANGHAI_TZ).date() == generated.date()
                and assessment.get('baselineSession') == previous_session(decision).isoformat()
                and assessment.get('dailyUsableCount', 0) > 0
                and assessment.get('snapshotUsage') == 'stock_directory_and_research_priority_only'
                and not run['candidates'])
        except (TypeError, ValueError, OverflowError):
            return False
    if quality.get("snapshot_count") == 0:
        return False
    # Valid E/M evidence is independent of the daily trend/model gates. Validate
    # its original publication, never refresh a saved quote when opening a page.
    if _opportunity_assessment_valid(run, historical=historical):
        return True
    if quality.get("stale") and not _refreshed_daily_observation(run, historical=historical):
        return False
    coverage = quality.get("quote_coverage") or {}
    if coverage.get("requested", 0) > 0 and not coverage.get("fresh", 0):
        return False
    if run.get("primarySelectionMode") == "daily_conditional":
        # Minute availability cannot veto this independent daily task. The
        # branch label alone is insufficient: its own evidence must be usable.
        return _daily_assessment_valid(run, historical=historical)
    if run.get("primarySelectionMode") in _DAILY_OBSERVATION_MODES:
        # A completed daily observation is a valid new snapshot, including a
        # deliberately empty formal list. Never retain yesterday's formal picks
        # merely because today's minute/market/sector/fund admission failed.
        if _daily_assessment_valid(run, historical=historical):
            return True
        if not run["candidates"]:
            return False
    minutes = quality.get("minute_coverage") or {}
    if (minutes.get("requested", 0) > 0 and not minutes.get("usable", 0)
            and not run.get("nextDayWatchlist") and not run.get("nextDayContinuationWatchlist")):
        return False
    return True


class LocalPicksDisplayStore:
    def __init__(self, db_manager: Any, *, data_dir=None):
        # The desktop supplies its persistent per-user YAO_SCOUT_DATA_DIR.
        # A stand-alone server still gets a stable location independent of cwd.
        root = Path(data_dir or os.getenv("YAO_SCOUT_DATA_DIR") or os.getenv("SCREENING_DATA_DIR")
                    or Path.home() / ".stock-king" / "data" / "picks").expanduser().resolve()
        self.path = root / "local-picks-display-v1.json"
        self.db = db_manager
        self.publications = PicksPublications(root)

    @property
    def _projection_path(self):
        return self.path.with_name('local-picks-display-view-v1.json')

    def _read_projection(self, stamp):
        try:
            packet = json.loads(self._projection_path.read_text(encoding='utf-8'))
            payload = packet['payload']
            run = payload['adaptive']
            if (packet.get('projectionVersion') == _PROJECTION_VERSION
                    and packet.get('sourceStamp') == list(stamp)
                    and payload.get('displaySnapshotVersion') == 1
                    and payload.get('schemaVersion') == STOCK_KING_SCHEMA_VERSION
                    and payload.get('displayRunId') == (run.get('run_id') or run.get('runId'))):
                return payload
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        return None

    def _write_projection(self, stamp, payload):
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.path.parent,
                    prefix='.local-picks-view-', suffix='.tmp', delete=False) as handle:
                temporary = Path(handle.name)
                json.dump({'projectionVersion': _PROJECTION_VERSION, 'sourceStamp': list(stamp),
                           'payload': payload}, handle, ensure_ascii=False, allow_nan=False)
            os.replace(temporary, self._projection_path)
        except (OSError, ValueError, TypeError):
            logger.warning('Unable to cache the display projection; the saved scan remains available')
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def publication(self, run):
        saved = run.get('publishedPicks')
        run_id = run.get('run_id') or run.get('runId')
        if isinstance(saved, dict) and saved.get('runId') == run_id and saved.get('status') == 'published':
            # Restore the compact index from the same frozen document after an interrupted commit.
            return self.publications.get(run_id) or publish_picks(self.path.parent, run, reason='restore')
        if isinstance(saved, dict) and saved.get('runId') == run_id and saved.get('status') == 'superseded':
            return saved
        return self.publications.get(run_id) or missing_publication(run)

    def records(self, *, run_id='', date='', symbol='', version='', scope='current'):
        if not (run_id or date or symbol or version or scope == 'history'):
            run = self.read().get('adaptive') or {}
            doc = run.get('publishedPicks')
            docs = [doc] if doc and doc.get('status') == 'published' else []
            status = 'published' if docs else 'unrecorded'
        else:
            docs = self.publications.history(run_id=run_id, date=date, symbol=symbol, version=version)
            status = 'ok' if docs else 'no_matches'
            if run_id and not docs and not self.publications.get(run_id):
                row = self.db.get_yao_run(run_id) if self.db is not None else None
                frozen = (row or {}).get('result') or {}
                if self.publication(frozen)['status'] == 'published':
                    docs = self.publications.history(run_id=run_id, date=date, symbol=symbol, version=version)
                    status = 'ok' if docs else 'no_matches'
                else:
                    status = 'unrecorded'
        return {'recordsVersion': RECORDS_VERSION, 'status': status, 'items': docs, 'count': len(docs)}

    @property
    def storage_key(self) -> str:
        return str(self.path)

    def _read_saved(self) -> dict[str, Any]:
        """Read under _display_lock; decode each file generation only once."""
        try:
            stamp = self._file_stamp()
            cached = _display_cache.get(self.storage_key)
            if cached and cached[0] == stamp:
                _display_cache.move_to_end(self.storage_key)
                response = deepcopy(cached[1])
                previous = response['adaptive'].get('publishedPicks') or {}
                if previous.get('status') == 'unrecorded':
                    recovered = self.publications.get(previous.get('runId'))
                    if recovered:
                        response['adaptive']['publishedPicks'] = recovered
                        count = published_count(recovered)
                        response.update(publishedPickCount=count, savedRecommendationCount=count, candidateCount=count)
                        self._cache_saved(stamp, deepcopy(response))
                return response
            projected = self._read_projection(stamp)
            if projected is not None:
                previous = projected['adaptive'].get('publishedPicks') or {}
                if previous.get('status') == 'unrecorded':
                    recovered = self.publications.get(previous.get('runId'))
                    if recovered:
                        projected['adaptive']['publishedPicks'] = recovered
                        count = published_count(recovered)
                        projected.update(publishedPickCount=count, savedRecommendationCount=count, candidateCount=count)
                        self._write_projection(stamp, projected)
                self._cache_saved(stamp, projected)
                return deepcopy(projected)
            value = json.loads(self.path.read_text(encoding="utf-8"))
            if (isinstance(value, dict) and value.get("displaySnapshotVersion") == 1
                    and value.get("schemaVersion") == STOCK_KING_SCHEMA_VERSION
                    and displayable_run(value.get("adaptive"), historical=True)):
                shown = _display_response({**value, **display_counts(value["adaptive"])})
                shown['adaptive']['publishedPicks'] = self.publication(value['adaptive'])
                count = published_count(shown['adaptive']['publishedPicks'])
                shown.update(publishedPickCount=count, savedRecommendationCount=count, candidateCount=count)
                self._write_projection(stamp, shown)
                self._cache_saved(stamp, shown)
                return deepcopy(shown)
        except (OSError, ValueError, TypeError):
            pass
        _display_cache.pop(self.storage_key, None)
        return {}

    def _file_stamp(self, path: Path | None = None) -> tuple[int, ...]:
        info = (path or self.path).stat()
        return info.st_mtime_ns, info.st_size, info.st_ctime_ns, info.st_dev, info.st_ino

    def _cache_saved(self, stamp: tuple[int, ...], shown: dict[str, Any]) -> None:
        _display_cache[self.storage_key] = (stamp, shown)
        _display_cache.move_to_end(self.storage_key)
        while len(_display_cache) > 8:
            _display_cache.popitem(last=False)

    def _history_identity(self) -> str:
        """Bind the small reconciliation checkpoint to this database, not IDs alone."""
        identity = getattr(self.db, 'display_history_identity', None)
        if not isinstance(identity, str):
            engine = getattr(self.db, '_engine', None)
            if engine is None:
                engine = getattr(getattr(self.db, '_SessionLocal', None), 'kw', {}).get('bind')
            url = getattr(engine, 'url', None) or getattr(getattr(engine, 'engine', None), 'url', None)
            if url is not None:
                identity = url.render_as_string(hide_password=True)
                if url.get_backend_name() == 'sqlite' and url.database not in (None, '', ':memory:'):
                    path = Path(url.database).resolve()
                    stat = path.stat()
                    identity += f'|{path}|{stat.st_dev}|{stat.st_ino}'
                else:
                    identity += f'|{id(engine)}'
            else:
                # Unknown adapters cannot reuse checkpoints across processes.
                identity = f'process:{os.getpid()}:{id(self.db)}'
        return hashlib.sha256(identity.encode('utf-8')).hexdigest()

    @property
    def _history_path(self) -> Path:
        return self.path.with_name('local-picks-display-history-v1.json')

    def _load_history_checked(self, identity: str) -> dict[tuple[Any, ...], datetime | None]:
        key = (self.storage_key, identity)
        if key not in _history_checked:
            checked = {}
            try:
                state = json.loads(self._history_path.read_text(encoding='utf-8'))
                if state.get('version') == 1 and state.get('databaseIdentity') == identity:
                    for item in state.get('checked', [])[:100]:
                        marker = item.get('marker')
                        if not isinstance(marker, list) or len(marker) != 4:
                            continue
                        completed = item.get('generatedAt')
                        parsed = datetime.fromisoformat(completed) if completed is not None else None
                        if parsed is not None and parsed.tzinfo is None:
                            continue
                        checked[tuple(marker)] = parsed
            except (OSError, ValueError, TypeError, AttributeError):
                pass
            _history_checked[key] = checked
        return dict(_history_checked[key])

    def _save_history_checked(self, identity: str, checked: dict[tuple[Any, ...], datetime | None]) -> None:
        """A failed checkpoint only causes revalidation; it cannot block display."""
        _history_checked[(self.storage_key, identity)] = dict(checked)
        temporary = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            state = {'version': 1, 'databaseIdentity': identity,
                'checked': [{'marker': list(marker), 'generatedAt': at.isoformat() if at is not None else None}
                            for marker, at in checked.items()]}
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.path.parent,
                    prefix='.local-picks-history-', suffix='.tmp', delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(state, handle, ensure_ascii=False, allow_nan=False)
            os.replace(temporary, self._history_path)
        except (OSError, ValueError, TypeError):
            logger.warning('Unable to persist display history checkpoint; future reads may revalidate history')
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def with_current_primary_readiness(self, payload: dict[str, Any], *, now=None) -> dict[str, Any]:
        """Enrich only the API response; frozen scans never become live evidence.

        In particular, do not pass historical candidates to the readiness
        reader: an old active prediction is not proof of a usable model now.
        The cold-start research list stays exactly as published in the snapshot.
        """
        from src.services.yao_scout.primary_readiness import read_primary_readiness
        current_at = now or datetime.now(_SHANGHAI_TZ)
        current = read_primary_readiness(self.path.parent, current_at)['primaryReadiness']
        configured = current.get('configuredChampionVersion')
        unavailable = 'primary_registry_unavailable' in current.get('blockerCodes', [])
        current = {**current, 'stateScope': 'current_registry', 'observedAt': current_at.isoformat(),
            'modelStatus': 'unknown' if unavailable else 'configured_requires_runtime_validation' if configured else 'not_configured',
            'modelUsableNow': None if unavailable or configured else False,
            'snapshotCandidatesReevaluated': False,
            'currentScan': None,
            'meaning': '当前学习登记状态；没有重新扫描行情、重算历史推荐或重新核验模型，研究列表仍为原快照。'}
        if unavailable:
            current.update(status='progress_unknown',
                message='当前学习登记状态读取失败，模型和样本进度未知；不能据此判断模型缺失。',
                action='稍后重试读取学习登记状态；继续保留原推荐快照。',
                blockerCodes=[code for code in current['blockerCodes'] if code != 'validated_model_missing'])
        from src.services.yao_scout.theme_feedback import ThemeFeedbackStore
        try:
            feedback = ThemeFeedbackStore(self.path.parent).read_context(current_at, include_today=True)['feedback']
        except Exception as error:
            feedback = {'status': 'unavailable', 'summary': '题材反馈读取暂不可用', 'gaps': [type(error).__name__]}
        return {**payload, 'currentPrimaryReadiness': current, 'currentThemeFeedback': feedback}

    def history_snapshot(self, run_id: str) -> dict[str, Any] | None:
        row = self.db.get_yao_run(run_id)
        if not row or row.get("mode") not in _SCAN_MODES:
            return None
        run = row.get("result")
        if not isinstance(run, dict) or not isinstance(run.get("candidates"), list):
            return None
        shown = _display_response({"adaptive": run})["adaptive"]
        shown['publishedPicks'] = self.publication(run)
        count = published_count(shown['publishedPicks'])
        return {"run_id": row["run_id"], "mode": row["mode"], "as_of": row.get("as_of"), "result": shown,
                "publishedPickCount": count}

    def read(self) -> dict[str, Any]:
        # Reading history never starts a live scan. The normal polling path
        # touches metadata columns and a cached projection, not historical JSON.
        chosen = None
        sync_error = False
        recovery = None
        with _display_lock:
            saved = self._read_saved()
        # Scheduled scans publish independently of an open desktop. The small
        # publication index points directly to the winning scan, so normal reads
        # never replay every older research result to discover that winner.
        # Older adapters can still contain unpublished legacy rows. Keep their
        # migration path; current database adapters publish every new scan.
        latest = self.publications.latest() if self.db is None or callable(
            getattr(self.db, 'list_yao_run_headers', None)) else None
        if latest:
            if saved.get('displayRunId') == latest['runId']:
                return saved
            if self.db is not None:
                try:
                    row = self.db.get_yao_run(latest['runId'])
                    result = (row or {}).get('result')
                    if displayable_run(result, historical=True):
                        return self.save(result, source='history')
                except Exception:
                    logger.warning('Unable to restore the latest published homepage', exc_info=True)
                return {**saved, 'displaySyncError': '最新推荐暂时读取失败，当前保留上次已保存结果'}
        if self.db is not None:
            try:
                if callable(getattr(self.db, 'list_yao_run_headers', None)):
                    rows = self.db.list_yao_run_headers(limit=100, modes=_SCAN_MODES,
                                                       statuses=tuple(sorted(_VALID_STATUSES)))
                    identity = self._history_identity()
                    markers = {(row.get('id'), row.get('run_id'), row.get('status'), row.get('as_of')) for row in rows}
                    with _display_lock:
                        checked = {marker: at for marker, at in self._load_history_checked(identity).items()
                                   if marker in markers}
                    inspected = {}
                    count = 0
                    invalid_history = False
                    for header in rows:
                        if header.get('mode') not in _SCAN_MODES or header.get('status') not in _VALID_STATUSES:
                            continue
                        marker = (header.get('id'), header.get('run_id'), header.get('status'), header.get('as_of'))
                        # IDs and as_of are not completion timestamps. Never
                        # prune uninspected older IDs after a partial recovery.
                        already_checked = marker in checked and (checked[marker] is None or
                            (saved and checked[marker] <= _generated_at(saved['adaptive'])))
                        if header.get('run_id') == saved.get('displayRunId'):
                            inspected[marker] = _generated_at(saved['adaptive'])
                            continue
                        if already_checked:
                            continue
                        if count >= _MAX_HISTORY_READS:
                            continue
                        row = self.db.get_yao_run(header['run_id'])
                        result = (row or {}).get('result')
                        count += 1
                        if displayable_run(result, historical=True):
                            inspected[marker] = _generated_at(result)
                            if chosen is None or _generated_at(result) > _generated_at(chosen):
                                chosen = result
                        else:
                            invalid_history = True
                            inspected[marker] = None
                    with _display_lock:
                        combined = self._load_history_checked(identity)
                        combined.update(inspected)
                        combined = {marker: at for marker, at in combined.items() if marker in markers}
                        if combined != self._load_history_checked(identity):
                            self._save_history_checked(identity, combined)
                    pending = sum(marker not in combined for marker in markers)
                    if pending:
                        recovery = {'status': 'recovering_history', 'remainingHeaders': pending,
                            'inspectedThisRead': count,
                            'message': '正在分批核对历史完成记录，当前已保存结果继续展示。'}
                    if invalid_history and (chosen is None or
                            (saved and _generated_at(chosen) <= _generated_at(saved['adaptive']))):
                        sync_error = True
                else:
                    # Compatibility for older adapters. DatabaseManager always
                    # implements the metadata-only path above.
                    rows = self.db.list_yao_display_runs(limit=100, modes=_SCAN_MODES,
                                                        statuses=tuple(sorted(_VALID_STATUSES)))
                    valid = [row for row in rows if row.get("mode") in _SCAN_MODES
                             and (displayable_run(row.get("result"), historical=True)
                                  or row.get('opportunity_recommendation_count', 0) > 0
                                  or _opportunity_header_valid(row, historical=True))]
                    newest = max(valid, key=lambda row: _generated_at(row["result"]), default=None)
                    with _display_lock:
                        saved = self._read_saved()
                    if newest and (not saved or _generated_at(newest["result"]) > _generated_at(saved["adaptive"])):
                        row = self.db.get_yao_run(newest["run_id"])
                        result = (row or {}).get("result")
                        if displayable_run(result, historical=True):
                            chosen = result
                        else:
                            sync_error = True
            except Exception:
                sync_error = True
                logger.warning("Unable to reconcile local picks with scan history; retaining saved display", exc_info=True)

        with _display_lock:
            # A manual refresh may have finished while the database was read.
            # Recheck the stat/cache under the lock: a concurrent manual save
            # wins over older history without decoding the same file twice.
            saved = self._read_saved()
            if sync_error:
                response = {**saved, "displaySyncError": "最新推荐暂时读取失败，当前保留上次已保存结果"}
                return {**response, 'displayRecovery': recovery} if recovery else response
            if chosen is None or (saved and _generated_at(chosen) <= _generated_at(saved["adaptive"])):
                return {**saved, 'displayRecovery': recovery} if recovery else saved
            response = self.save(chosen, source="history" if saved else "migration")
            return {**response, 'displayRecovery': recovery} if recovery else response

    def save(self, run: dict[str, Any], *, source: str = "manual") -> dict[str, Any]:
        if (run.get('publishedPicks') or {}).get('status') == 'superseded':
            return self.read()
        if not displayable_run(run, historical=source in {"history", "migration"}):
            message = run.get("message") or {
                "skipped_non_trading_day": "当前不是交易日，本轮未刷新，已保留上次结果",
            }.get(run.get("status")) or "行情或证据不可用，本轮未刷新，已保留上次结果"
            coverage = (run.get("dataQuality") or run.get("data_quality") or {}).get("quote_coverage") or {}
            minutes = (run.get("dataQuality") or run.get("data_quality") or {}).get("minute_coverage") or {}
            quote_missing = coverage.get("requested", 0) > 0 and not coverage.get("fresh", 0)
            minute_missing = minutes.get("requested", 0) > 0 and not minutes.get("usable", 0)
            if run.get('premarketAssessment'):
                message = '昨夜已完成日线不足或开盘预案窗口已结束，本轮未生成有效预案；已保留上次结果'
            elif run.get('primarySelectionMode') in _DAILY_OBSERVATION_MODES | {'daily_conditional'}:
                message = _daily_refresh_error(run)
            elif quote_missing or minute_missing:
                message = ("本轮全部实时报价缺失或过期，无法核验推荐；已保留上次结果" if quote_missing
                           else "本轮全部有效分钟价格结构缺失，无法核验推荐；已保留上次结果")
                try:
                    stamp = datetime.fromisoformat(run.get("generatedAt") or run.get("as_of") or "")
                    if stamp.tzinfo is not None and stamp.astimezone(_SHANGHAI_TZ).time() < time(9, 30):
                        message = "盘前预案所需的昨夜数据尚未核验完成；已保留上次结果"
                except (TypeError, ValueError):
                    pass
            raise ValueError(message)
        with _display_lock:
            saved = self._read_saved()
            if (saved.get('displayRunId') and saved.get('displayRunId') == (run.get('run_id') or run.get('runId'))
                    and (saved['adaptive'].get('publishedPicks') or {}).get('status') == 'published'):
                return saved
        generated_at = run.get("generatedAt") or run.get("as_of") or run.get("cutoff_at")
        payload = {
            "schemaVersion": STOCK_KING_SCHEMA_VERSION,
            "methodologyVersion": run.get("modelVersion") or STOCK_KING_METHODOLOGY_VERSION,
            "displaySnapshotVersion": 1,
            "displaySource": source,
            "generatedAt": generated_at,
            "asOfDate": str(generated_at or "")[:10],
            "scanSlot": run.get("scanSlot", "live"),
            "candidateCount": len(run.get("candidates") or []),
            **display_counts(run),
            "adaptive": run,
            "tiers": {}, "kechuang": [], "nonKeChuang": [],
            "cacheHit": False,
        }
        shown = _display_response(payload)
        with _display_lock:
            saved = self._read_saved()
            if saved and (_generated_at(saved['adaptive']) > _generated_at(run) or (
                    _generated_at(saved['adaptive']) == _generated_at(run) and saved.get('displayRunId') != payload['displayRunId'])):
                return saved
            written_stamp = None
            def write_snapshot(publication):
                nonlocal written_stamp
                payload['adaptive'] = {**run, 'publishedPicks': publication}
                shown['adaptive']['publishedPicks'] = publication
                count = published_count(publication)
                for target in (shown, payload):
                    target.update(publishedPickCount=count, savedRecommendationCount=count, candidateCount=count)
                encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False)
                self.path.parent.mkdir(parents=True, exist_ok=True)
                temporary = None
                try:
                    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent,
                                                     prefix=".local-picks-", suffix=".tmp", delete=False) as handle:
                        temporary = Path(handle.name)
                        handle.write(encoded)
                        handle.flush()
                        os.fsync(handle.fileno())
                    written_stamp = self._file_stamp(temporary)
                    os.replace(temporary, self.path)
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
            if payload['displayRunId']:
                publication = publish_picks(self.path.parent, run, screen=shown['adaptive'].get('customScreen'),
                    reason=source if source in {'history','migration'} else 'scan',
                    persist=write_snapshot, current_only=True)
                if publication is None:
                    return self._read_saved()
            else:
                write_snapshot(missing_publication(run))
            if self._file_stamp() == written_stamp:
                self._write_projection(written_stamp, shown)
                self._cache_saved(written_stamp, deepcopy(shown))
            else:
                _display_cache.pop(self.storage_key, None)
                shown = self._read_saved()
        return shown
