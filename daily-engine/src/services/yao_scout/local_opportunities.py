"""Local-only T..T+5 selection. No language model is reachable from scans."""
from __future__ import annotations
from datetime import datetime, time, timedelta
from time import monotonic
import json
import os
import sqlite3
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from uuid import uuid4
import pandas as pd
from src.services.yao_scout.daily_opportunities import DailyOpportunityService, mainboard, clean, finite, validate_candidate, quote_check
from src.services.yao_scout.local_observation_review import review_local_observations, read_observation_reminders_batch
from src.services.yao_scout.recommendation_evidence import VERSION, research_queue, research_queue_limit, daily_evidence, explain_candidate, evidence_order
from src.services.yao_scout.v11_factors import SCORE_VERSION, score_v11
from src.services.yao_scout.minute_history import bounded_fetch_map
from src.services.yao_scout.local_algorithm import algorithm_contract, is_entry_eligible
from src.services.yao_scout.primary_policy import evaluate_primary_admission, policy_contract
from src.services.yao_scout.strategy_channels import strategy_window


def fund_collection_order(codes, intraday):
    """Spend limited network time first on still-viable minute conditions.

    This only orders I/O. Every stock remains requested and final admission
    rechecks all price, volume, source, sector, fund and risk requirements.
    """
    def potential(code):
        packet = intraday.get(code) or {}
        metrics = packet.get('metrics') or {}
        return (packet.get('historyDays') == 20
            and (finite(metrics.get('relative_amount_3m_20d')) or 0) > 1
            and (finite(metrics.get('speed_3m_pct')) or 0) > 0
            and (finite(metrics.get('speed_5m_pct')) or 0) > 0)
    return sorted(codes, key=lambda code: not potential(code))


def allocate_profile_candidates(ordered, profile, limit):
    from .decision_policy import allocate_portfolio
    allocation = allocate_portfolio([row for row in ordered if is_entry_eligible(row, profile)])
    return allocate_portfolio(allocation['candidates'][:max(0, min(5, int(limit)))])


def _merge_strategy_evidence(target, incoming, cutoff, activity_codes=()):
    from .strategy_market import prefer_strategy_path
    for code, path in incoming.get('stocks', {}).items():
        best = prefer_strategy_path(target['stocks'].get(code), path, cutoff, require_activity=code in activity_codes)
        if best:
            target['stocks'][code] = best
    best_index = prefer_strategy_path(target.get('benchmark'), incoming.get('benchmark'), cutoff)
    if best_index:
        target['benchmark'] = best_index
    for key in ('providerPlanned', 'providerObserved'):
        target[key] = target.get(key, 0) + incoming.get(key, 0)


class LocalOpportunityService(DailyOpportunityService):
    persistent_claims = True

    def _run(self, scan_slot='live', *, strategy_id='all', strategy_rules=None, **kwargs):
        from copy import deepcopy
        from .strategy_channels import StrategyRuleStore, catalog_rules
        official = kwargs.get('official')
        if official is True or (official is None and scan_slot != 'live'):
            strategy_id = 'all'
        rules = (StrategyRuleStore(self.yao.data_dir / 'strategy-rules-v1.sqlite3').list()
                 if strategy_rules is None else deepcopy(strategy_rules))
        catalog = catalog_rules(rules)
        if strategy_id != 'all' and not any(row['id'] == strategy_id and row.get('enabled') for row in catalog):
            raise ValueError('所选打法不存在或尚未启用，请重新选择')
        activity_required = any(rule.get('enabled') and strategy_id in ('all', rule['id'])
                                and rule.get('baseStrategy', rule['id']) in ('divergence_strength', 'countertrend_leader')
                                for rule in catalog)
        self._strategy_context = {'id': strategy_id, 'rules': deepcopy(rules), 'activityRequired': activity_required}
        return super()._run(scan_slot, **kwargs)

    def __init__(self, yao, ai_config=None, *, minute_fetcher=None, sector_fetcher=None, fund_fetcher=None, context_provider=None, theme_fetcher=None, progress_callback=None, selection_mode='auto', opportunity_research=True, **kwargs):
        super().__init__(yao, None, **kwargs)
        self.minute_fetcher = minute_fetcher
        self.sector_fetcher, self.fund_fetcher = sector_fetcher, fund_fetcher
        self.context_provider = context_provider
        self.theme_fetcher = theme_fetcher
        self.progress_callback = progress_callback
        if selection_mode not in ('auto', 'intraday'):
            raise ValueError('selection_mode must be auto or intraday')
        self.selection_mode = selection_mode
        self.opportunity_research = bool(opportunity_research)

    def _progress(self, progress, message):
        if self.progress_callback:
            self.progress_callback(progress, message)

    def _history(self):
        """Local scans consume bounded seeds, never a hundred full market runs."""
        from .premarket import previous_session
        now = self.clock()
        reader = getattr(self.db, 'list_yao_scan_history', None)
        if callable(reader):
            packet = reader(now=now, previous_day=previous_session(now), limit=100,
                            result_limit=4, budget_seconds=5)
            headers, rows = packet['headers'], packet['rows']
            gaps = packet.get('gaps') or []
        else:
            # Small legacy adapters/test doubles lack the projection API. Never
            # issue the historical 100-result query through this fallback.
            headers = self.db.list_yao_runs(limit=100, include_result=False)
            rows = self.db.list_yao_runs(limit=4, include_result=True)
            rows = [row for row in rows if str(row.get('mode', '')).startswith('king_')]
            gaps = ['legacy_history_adapter_limited_to_four_results']
        days = {row.get('marketDay') or str(row.get('as_of') or '')[:10]
                for row in headers if str(row.get('mode', '')).startswith('king_') and row.get('as_of')}
        return rows, {'targetTradingDays': 20, 'availableTradingDays': min(20, len(days)),
            'coverage': '最近100轮仅统计日期；当日与前交易日各至多2轮紧凑种子，不读取完整研究证据',
            'status': 'ready' if len(days) >= 20 else 'insufficient_history',
            'projectedRunCount': len(rows), 'maximumProjectedRuns': 4, 'gaps': gaps}

    def _observe_market_emotion(self, frame, received_at):
        from .research_factors import MarketEmotionArchive
        try:
            # Save what was genuinely received before slow per-stock research.
            # The scoring layer later rechecks its original source timestamp.
            return MarketEmotionArchive(self.yao.data_dir / 'market-emotion').observe(
                frame, received_at, received_at=received_at)
        except Exception as exc:
            return {'status': 'unavailable', 'score': None, 'asOf': None,
                    'features': {}, 'regime': 'unknown', 'source': 'market-emotion-archive',
                    'gaps': ['市场情绪归档不可用：' + type(exc).__name__],
                    'validationStatus': 'unvalidated_starting_points'}

    @staticmethod
    def _research_coverage(quality, frame, queued):
        universe_count = int(frame['code'].nunique())
        quality.update(research_count=len(queued), research_universe_count=universe_count,
                       deep_research_count=0,
                       research_limit=research_queue_limit(universe_count),
                       research_policy='mainboard_theme_first_with_frozen_controls_v1',
                       research_coverage=(f'全主板初筛{universe_count}只；按主板池10%向上取整、至少300只'
                                          f'且不超过实际股票数，热门题材核心股优先，其余保留资金/状态变化对照，本轮{len(queued)}只进入深研；'
                                          '未深研股票不作已排除或无机会结论'))

    @staticmethod
    def _factor_availability(candidate, minute):
        """Distinguish observed factor values from missing inputs and directions."""
        availability = candidate.setdefault('factorAvailability', {})
        scores = candidate.get('factorScores') or {}
        for key in ('M','V','T','W','B','L'):
            observed = scores.get(key) is not None
            reason = None
            if not observed:
                reason = ('missing_verified_float_shares_or_interval_volume' if key=='T' else
                          'order_book_missing_stale_or_invalid' if key=='L' else
                          'minute_window_or_historical_baseline_missing')
            availability[key] = {'status':'observed' if observed else 'unavailable',
                'available':observed, 'sourceAsOf':((candidate.get('tradability') or {}).get('sourceTime')
                    if key == 'L' else (minute or {}).get('asOf')),
                'requestedCutoffAt':candidate.get('factorCutoffAt'),
                'reasonCodes':[reason] if reason else []}
        for key in ('C','G','E','H'):
            packet = (candidate.get('researchFactors') or {}).get(key) or {}
            observed = packet.get('status')=='observed' and packet.get('score') is not None
            reason = None if observed else {
                'C':'point_in_time_event_coverage_unavailable',
                'G':'completed_daily_history_or_unadjusted_price_basis_unavailable',
                'E':'whole_market_source_timestamp_or_history_unavailable',
                'H':'point_in_time_concept_membership_or_coverage_unavailable'}[key]
            availability[key] = {'status':packet.get('status','unavailable'), 'available':observed,
                'source':packet.get('source'), 'sourceAsOf':packet.get('asOf'),
                'reasonCodes':[reason] if reason else [], 'gaps':list(packet.get('gaps') or []),
                'includedInDecision':key!='H' and (candidate.get('v11Inputs') or {}).get('research_'+key+'_score') is not None}
        for key, packet in availability.items():
            packet['scoreAvailable'] = scores.get(key) is not None
            packet['missing_reason'] = (packet.get('reasonCodes') or [None])[0]

    def _verify_archived_quotes(self, codes, now, *, quotes=None, timeout=30, lineage_cutoff=None):
        """Automatically attach independent public prices to archived identities.

        A quote is evidence only for its own session and provider timestamp.
        Existing quarantines and absent identities are never repaired here.
        """
        from .minute_history import MinuteArchive
        directory = self.yao.data_dir/'minute_history'
        path = directory/'minute-bars-v2.sqlite3'
        if not path.exists():
            return {'status':'unavailable','reason':'minute_archive_missing','requested':0,
                    'verified':0,'unknown':0,'tainted':0,'deferred':0,'lineages':{}}
        deadline = monotonic()+max(0,timeout)
        day = now.date().isoformat()
        try:
            with sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=1) as db:
                archived = {row[0] for row in db.execute('SELECT code FROM sessions WHERE day=?',(day,))}
        except sqlite3.Error as error:
            return {'status':'unavailable','reason':'minute_archive_'+type(error).__name__,
                    'requested':len(codes),'verified':0,'unknown':0,'tainted':0,
                    'deferred':len(codes),'lineages':{}}
        requested = list(dict.fromkeys(code for code in codes if code in archived))
        if not requested:
            return {'status':'no_current_session','requested':0,'verified':0,'unknown':0,
                    'tainted':0,'deferred':0,'lineages':{}}
        if quotes is None:
            groups = [requested[start:start+20] for start in range(0,len(requested),20)]
            packets, _ = bounded_fetch_map(self._quotes,groups,workers=4,
                timeout=max(0,(deadline-monotonic())*.65))
            quotes = {code:quote for packet in packets for code,quote in packet.items()}
        archives, _ = bounded_fetch_map(lambda _:MinuteArchive(directory),[None],workers=1,
                                       timeout=max(0,deadline-monotonic()))
        if not archives:
            return {'status':'partial','reason':'independent_verification_deadline_exhausted',
                    'requested':len(requested),'verified':0,'unknown':0,'tainted':0,
                    'deferred':len(requested),'lineages':{}}
        archive = archives[0]
        def verify(code):
            if monotonic() >= deadline or not quotes.get(code):
                return code, None
            try:
                lineage = archive.verify_quote(code, quotes[code], now)
                if lineage_cutoff is not None:
                    lineage = archive.quality(code, lineage_cutoff, [day])
                return code, lineage
            except (OSError,ValueError,TypeError,KeyError,sqlite3.Error) as error:
                return code, {'status':'unknown','reasonCodes':['independent_quote_verification_'+type(error).__name__],
                              'sessions':[]}
        completed, missing = bounded_fetch_map(verify,requested,workers=4,timeout=max(0,deadline-monotonic()))
        lineages = {code:lineage for code,lineage in completed if lineage is not None}
        return {'status':'completed' if len(lineages)==len(requested) else 'partial',
                'requested':len(requested),'verified':sum(row.get('status')=='verified' for row in lineages.values()),
                'unknown':sum(row.get('status')=='unknown' for row in lineages.values()),
                'tainted':sum(row.get('status')=='tainted' for row in lineages.values()),
                'deferred':len(requested)-len(lineages), 'asOf':now.isoformat(),
                'reasonCounts':{reason:sum(reason in row.get('reasonCodes',[]) for row in lineages.values())
                    for reason in sorted({reason for row in lineages.values() for reason in row.get('reasonCodes',[])})},
                'meaning':'独立报价核验已存分钟身份与价格范围；不代表逐笔成交或未知旧日已补齐',
                'lineages':lineages}

    @staticmethod
    def _refresh_verified_lineage(original, current):
        from .minute_integrity import _lineage
        if not original or not original.get('sessions'):
            if current.get('status') == 'tainted':
                return current
            return original or {'status':'unknown','reasonCodes':['minute_lineage_unavailable']}
        updates = {(row['code'],row['day']):row for row in current.get('sessions',[])}
        sessions = []
        for old in original['sessions']:
            new = updates.get((old['code'],old['day']))
            if new and new.get('revision') != old.get('revision'):
                # Recomputing metadata must never pretend old factor values
                # were calculated from minutes received only after scoring.
                old = {**old, 'status':'tainted', 'reasonCodes':['minute_revision_changed_after_factor_calculation']}
            elif new:
                old = new
            sessions.append(old)
        return _lineage(sessions)

    def _scan(self, run, quality, history, dlm, previous, now, slot, top_n):
        from .premarket import opening_phase
        target = run['delivery'].get('target_at')
        objective_at = datetime.fromisoformat(target) if run.get('official') and target else now
        opening_mode = opening_phase(objective_at) is not None
        overnight = []
        if opening_mode:
            from .premarket import previous_session
            baseline = previous_session(objective_at)
            for record in history:
                saved = record.get('result') or {}
                try:
                    at = datetime.fromisoformat(saved.get('generatedAt') or record.get('as_of') or '')
                    if at.tzinfo is None or at > now or at.astimezone(objective_at.tzinfo).date() != baseline:
                        continue
                except (TypeError, ValueError):
                    continue
                for key in ('nextDayWatchlist', 'nextDayContinuationWatchlist', 'candidates'):
                    overnight.extend(row for row in saved.get(key) or [] if isinstance(row, dict))
        stage_started = monotonic()
        stage_name = 'snapshot'
        quality['stageTimingsMs'] = {}
        quality['stageIncompleteCounts'] = {}
        quality['stageBudgetsSeconds'] = {}
        quality['stageMissingReasons'] = {}
        target_at = run['delivery'].get('target_at')
        deadline_at = (datetime.fromisoformat(target_at) + timedelta(seconds=120)
                       if run.get('official') and target_at else self.clock() + timedelta(seconds=120))
        scan_deadline = monotonic() + max(0, (deadline_at-self.clock()).total_seconds())
        archive_reserve = 6 if self.opportunity_research and not opening_mode else 0
        quote_reserve = 15
        quality['collectionPolicy'] = {'mode': 'cached_history_and_incremental_minutes',
            'deadlineAt': deadline_at.isoformat(), 'historicalBackfillInScan': False,
            'quoteReserveSeconds': quote_reserve, 'fundArchiveReserveSeconds': archive_reserve}
        def remaining(reserve=0):
            # Both clocks are bounded: wall time enforces delivery, monotonic
            # protects against clock adjustments during a provider request.
            return max(0, min(scan_deadline-monotonic(),
                              (deadline_at-self.clock()).total_seconds())-reserve)
        def budget_for(name, timeout, *, reserve=None):
            if reserve is None:
                reserve = quote_reserve + archive_reserve
            budget = min(timeout, remaining(reserve))
            quality['stageBudgetsSeconds'][name] = budget
            return budget
        def stage(name, progress, message):
            nonlocal stage_started, stage_name
            tick = monotonic()
            quality['stageTimingsMs'][stage_name] = round((tick-stage_started)*1000)
            stage_name, stage_started = name, tick
            self._progress(progress, message)
        def fetch_batch(name, fetch, items, timeout, *, deadline_aware=False, workers=4,
                        reserve=None, shared_deadline=None):
            items = list(items)
            # Universe coverage must not multiply delivery latency. Unfinished
            # symbols remain explicit missing observations, never false signals.
            reserve = 0 if name == 'final_quotes' else quote_reserve+archive_reserve if reserve is None else reserve
            budget = budget_for(name, timeout, reserve=reserve)
            if shared_deadline is not None:
                budget = min(budget, max(0, shared_deadline-monotonic()))
                quality['stageBudgetsSeconds'][name] = budget
            deadline = shared_deadline if shared_deadline is not None else monotonic()+budget
            operation = (lambda item: fetch(item, deadline)) if deadline_aware else fetch
            if deadline_aware:
                operation.__name__ = getattr(fetch, '__name__', 'fetch')
            results, unfinished = bounded_fetch_map(operation, items, workers=workers, timeout=budget)
            quality['stageIncompleteCounts'][name] = len(unfinished)
            if unfinished:
                quality['stageMissingReasons'][name] = ('scan_deadline_exhausted' if budget<=0
                    else 'provider_failed_or_stage_deadline_exhausted')
            return results
        self._progress(12, '正在读取全市场行情')
        from src.services.software_market import SoftwareMarketClient
        software_market = SoftwareMarketClient.from_environment()
        snapshots = fetch_batch('snapshot', lambda _: self.yao._fetch_snapshot(), [None], 25)
        if not snapshots and opening_mode and overnight:
            snapshot = pd.DataFrame(overnight).drop_duplicates('code')
            snapshot.attrs.update(stale=True, snapshot_source='previous_session_saved_research')
            quality['snapshot_fallback'] = 'overnight_directory_only'
        elif not snapshots:
            raise ValueError('全市场行情请求超时或失败，本轮保留历史结果')
        else:
            snapshot = snapshots[0]
        snapshot_received_at = self.clock()
        frame = mainboard(snapshot)
        from .discovery_snapshot import DiscoverySnapshotStore
        discovery_store = DiscoverySnapshotStore(self.yao.data_dir)
        previous_frame = discovery_store.read(snapshot_received_at) if self.opportunity_research else None
        frame.attrs['captured_at'] = snapshot_received_at.isoformat()
        if frame.empty and opening_mode and overnight:
            snapshot = pd.DataFrame(overnight).drop_duplicates('code')
            snapshot.attrs.update(stale=True, snapshot_source='previous_session_saved_research')
            frame = mainboard(snapshot)
            quality['snapshot_fallback'] = 'overnight_directory_only'
        quality.update(self.yao._snapshot_meta(snapshot, point_in_time_ok=False))
        quality.update(snapshot_count=len(snapshot), mainboard_count=len(frame), llm_calls=0)
        repairable_directory = bool(getattr(software_market, 'available', False)
            and snapshot.attrs.get('directory_complete'))
        if frame.empty or (snapshot.attrs.get('stale') and not opening_mode and not repairable_directory):
            raise ValueError('全市场行情为空或陈旧，本轮保留历史结果')
        emotion = self._observe_market_emotion(frame, snapshot_received_at) if not opening_mode else {}
        from .theme_feedback import ThemeFeedbackStore
        from .theme_rotation import fetch_theme_market, build_theme_board, prioritize_theme_queue
        theme_context = {'history': [], 'feedback': {'status': 'unavailable', 'summary': '尚无已完成题材复盘'}}
        try:
            theme_context = ThemeFeedbackStore(self.yao.data_dir).read_context(self.clock())
        except (OSError, ValueError, TypeError, sqlite3.Error):
            pass
        run['themeFeedback'] = theme_context['feedback']
        market_context_packet = {}
        run['themeBoard'] = {'status': 'unavailable', 'themes': [], 'selection': {'selectedIds': []},
            'gaps': ['盘前仅显示上一轮已保存主线，连续交易阶段重新核验当前题材']}
        # The former heat score is no longer a fallback recommendation engine.
        # A queue gives several forms of activity a chance to be researched;
        # independent price, structure and remaining-space evidence decides entry.
        queued = clean(research_queue(frame, now=None if opening_mode else self.clock(),
                                      previous_frame=previous_frame))
        if opening_mode:
            # Overnight selections seed the research queue, never the new result.
            # Recheck every name against completed daily bars and today's quote.
            seeds = [str(row.get('code')) for row in overnight]
            lookup = {row['code']: row for row in clean(frame.to_dict('records'))}
            order = list(dict.fromkeys([*seeds, *(row['code'] for row in queued)]))
            queued = [lookup[code] for code in order if code in lookup][:research_queue_limit(len(frame))]
            quality['overnight_seed_count'] = len(set(seeds) & set(lookup))
        self._research_coverage(quality, frame, queued)
        run.update(model_version=SCORE_VERSION, modelVersion=SCORE_VERSION, recommendationLogicVersion=SCORE_VERSION,
                   evidenceVersion=VERSION,
                   algorithm=algorithm_contract(), aiAudit=[], aiReviewStatus='not_requested', evidenceInsufficient=[])
        from .morning_task import MORNING_TASK_ID, morning_queue
        objective_at = datetime.fromisoformat(target_at) if run.get('official') and target_at else now
        is_morning = morning_queue(slot, objective_at) is not None
        run['primaryObjective'] = MORNING_TASK_ID if is_morning else 'entry_today_exit_next_session'
        run['recommendationPolicy'] = policy_contract()
        old = {p.get('code') for p in previous.get('candidates', [])}
        quality.update(model_universe_count=0,
                       selection_method='先核验热门题材与核心成员，再研究资金、持续走势及入场位置；保留未选对照和每日反馈',
                       chatgpt_alignment='市场主线→题材核心股→入场核验→每日价格观察与次日主线优先级反馈；规则排序不是胜率')
        software_market.read_timeout = 12
        stage('daily_history', 20, f'已读取 {len(frame)} 只主板股票，正在核验 {len(queued)} 只日线证据')
        from .research_factors import character_factor, event_factor
        from .theme_evidence import theme_factor
        def history_for(item):
            cache = self.yao.data_dir/'daily_history'/'scan-cache-v1'/str(item['code'])
            saved = None
            try:
                payload = json.loads(cache.read_text(encoding='utf-8'))
                if payload.get('code') == item['code'] and datetime.fromisoformat(payload['observedAt']) <= now:
                    saved = pd.DataFrame(payload['bars'])
                    # A partial T bar saved at 10:00 must not become a completed
                    # previous-session close merely because the date advanced.
                    completed_before = datetime.fromisoformat(payload['observedAt']).date()
                    dates = pd.to_datetime(saved['date'], errors='coerce', utc=True).dt.tz_convert('Asia/Shanghai').dt.date
                    saved = saved.loc[dates < completed_before].copy()
                    saved.attrs.update(payload.get('attrs') or {})
            except (OSError, ValueError, KeyError, TypeError):
                pass
            cached_evidence = daily_evidence(saved, now)
            if cached_evidence.get('metrics'):
                cached_evidence['characterFactor'] = character_factor(saved, now,
                    price_basis=saved.attrs.get('daily_adjustment'))
                cached_evidence['collectionMode'] = 'cache'
                return item['code'], cached_evidence
            try:
                if software_market.available:
                    packet = software_market.bars(item['code'],period='101',count=10 if saved is not None else 260)
                    raw = pd.DataFrame(packet.get('bars') or [])
                    if not raw.empty:
                        raw['date'] = raw['end']
                        raw.attrs['daily_source'] = ('software:go/' + str(packet.get('source') or 'unknown')
                            + '; adjustment=' + str(packet.get('adjustment') or 'unknown'))
                        raw.attrs['daily_adjustment'] = packet.get('adjustment')
                        if saved is not None and saved.attrs.get('daily_adjustment') == raw.attrs.get('daily_adjustment'):
                            attrs = dict(raw.attrs)
                            raw = pd.concat([saved, raw], ignore_index=True).drop_duplicates('date', keep='last')
                            raw.attrs.update(attrs)
                else:
                    # Sina's daily endpoint provides unadjusted prices; adjusted
                    # historical highs cannot establish exchange limit touches.
                    raw = self.yao.history_fetcher(item['code'], lookback_days=400, source='sina', retries=1,
                        cache_dir=self.yao.data_dir / 'daily_history', cache_ttl_seconds=3600)
                    if raw is not None and raw.attrs.get('daily_source') == 'sina':
                        raw.attrs['daily_adjustment'] = 'unadjusted'
                if raw is not None and not raw.empty:
                    dates = pd.to_datetime(raw['date'], errors='coerce', utc=True).dt.tz_convert('Asia/Shanghai').dt.date
                    raw = raw.loc[dates < now.date()].copy()
                    cache.parent.mkdir(parents=True, exist_ok=True)
                    temporary = cache.with_name(cache.name+'.'+uuid4().hex+'.tmp')
                    try:
                        temporary.write_text(json.dumps({'code': item['code'], 'observedAt': self.clock().isoformat(),
                            'attrs': dict(raw.attrs), 'bars': clean(raw.to_dict('records'))}, ensure_ascii=False, default=str),encoding='utf-8')
                        os.replace(temporary, cache)
                    finally:
                        temporary.unlink(missing_ok=True)
            except Exception:
                raw = None
            evidence = daily_evidence(raw, now)
            evidence['characterFactor'] = character_factor(raw, now,
                price_basis=raw.attrs.get('daily_adjustment') if raw is not None else None)
            evidence['collectionMode'] = 'incremental' if saved is not None else 'initial_daily_snapshot'
            return item['code'], evidence
        daily = dict(fetch_batch('daily_history', history_for, queued, 25))
        from .history_preparation import read_preparation_status
        preparation = read_preparation_status(self.yao.data_dir/'minute_history', self.clock())
        prepared_details = preparation.get('details') or {}
        prepared_clocks = sorted({row.get('baselineClock') for row in prepared_details.values() if row.get('baselineClock')})
        preparation['baselineClock'] = prepared_clocks[0] if len(prepared_clocks) == 1 else None
        def publish_daily(items, contexts, quotes, completed, *, standalone=False):
            from .daily_primary import build_daily_candidates, TASK_ID
            if standalone and target_at and run.get('official') and (completed-datetime.fromisoformat(target_at)).total_seconds() >= 120:
                raise ValueError('错过计划时点，未用后续行情补造日线推荐')
            packet = build_daily_candidates(items, daily, quotes, completed,
                top_n=top_n, contexts=contexts, market_evidence=emotion)
            assessment = packet['dailyAssessment']
            run.update(packet)
            run['dailyObservationQuotes'] = {row['code']: dict(quotes[row['code']]) for row in items
                if row.get('code') in quotes}
            if standalone:
                run.update(primarySelectionMode='daily_observation', primaryObjective=TASK_ID,
                    candidates=[], profileCandidates={key: [] for key in ('conservative','regular','aggressive')},
                    status='completed_observations' if assessment['dailyUsableCount'] else 'no_candidates_with_coverage_limits',
                    message='本轮正式主榜为空；' + assessment.get('message', '日线研究证据尚未齐备。'),
                    marketSummary='主榜要求分钟、板块、资金与市场广度完整通过；日线条件仅供观察，不确认持续主升。')
            run['dailyObservationPolicy'] = {'version': assessment['version'], 'observationOnly': True,
                'formalRecommendationAllowed': False, 'validationStatus': 'unvalidated_rules',
                'missingPolicy': 'observation_only_never_fill_primary', 'mainRiseConfirmed': False}
            run['historyPreparation'] = {key: preparation.get(key) for key in
                ('status', 'ready', 'requested', 'pending', 'updatedAt', 'targetSession', 'baselineClock', 'reason')}
            run['historyPreparation']['message'] = '分钟历史按股票准备；缺分钟确认的日线结果只进入观察区。'
            quality['daily_selection'] = assessment
            quality['deep_research_count'] = len(daily)
            if standalone:
                quality['quote_coverage'] = {'requested': len(items),
                    'fresh': sum(not quote_check(quotes.get(row['code']) or {}, row['code'], completed) for row in items),
                    'missing': sum(bool(quote_check(quotes.get(row['code']) or {}, row['code'], completed)) for row in items),
                    'providers': sorted({q['source'] for q in quotes.values() if q.get('source')})}
            quality['stageTimingsMs'][stage_name] = round((monotonic()-stage_started)*1000)
            if standalone:
                run['cutoff_at'] = completed.isoformat()
                run['delivery']['decision_at'] = completed.isoformat()
                # An observation never grants or extends a formal delivery window.
                run['delivery']['expires_at'] = None
                if target_at:
                    run['delivery']['late_seconds'] = max(0, (completed-datetime.fromisoformat(target_at)).total_seconds())
        if opening_mode:
            from .premarket import build_premarket_candidates
            from src.services.akshare_context import AkshareContextProvider, for_stock
            if self.opportunity_research:
                run['strategyMarketEvidence'] = strategy_window(objective_at)
            # The opening path has no minute, sector-minute or fund-minute I/O.
            # Those windows do not yet exist and cannot confirm an auction.
            stage('opening_context', 55, '正在核验昨夜结构与已披露风险，准备集合竞价条件推荐')
            provider = self.context_provider or AkshareContextProvider(
                self.yao.data_dir / 'akshare-context', clock=self.clock, timeout=10)
            bundles = fetch_batch('opening_context', lambda _: provider.collect(self.clock()), [None], 10)
            contexts = {row['code']: for_stock(bundles[0], row['code'], self.clock()) for row in queued} if bundles else {}
            self._await_target(run)
            stage('final_quotes', 88, '正在核验集合竞价或开盘报价，分钟线不作为盘前前提')
            codes = [row['code'] for row in queued]
            batches = fetch_batch('final_quotes', self._quotes,
                [codes[start:start+20] for start in range(0, len(codes), 20)], 15)
            quotes = {code: quote for batch in batches for code, quote in batch.items()}
            completed = self.clock()
            all_strategies = (getattr(self, '_strategy_context', None) or {}).get('id', 'all') == 'all'
            auction_mode = slot == '0925' or (slot == 'live' and all_strategies
                and time(9,25) <= objective_at.time() < time(9,30))
            if auction_mode:
                from .opening_auction import build_auction
                from src.services.akshare_context import for_stocks
                # Starting from a directory, also query today's opening prints for names
                # outside the prior-session technical research queue.
                ordered = {row['code']: row for row in [*queued, *clean(frame.to_dict('records'))]}
                additional = [code for code in ordered if not (quotes.get(code) or {}).get('opening_print')]
                if additional and completed.time() < time(9,30):
                    settle = completed.replace(hour=9, minute=25, second=5, microsecond=0)
                    if completed < settle:
                        self.sleeper((settle-completed).total_seconds())
                    refreshed = fetch_batch('auction_prints', self._quotes,
                        [additional[i:i+20] for i in range(0,len(additional),20)], 25, reserve=0)
                    for batch in refreshed:
                        quotes.update(batch)
                completed = self.clock()
                if (completed.time() >= time(9,30) or (target_at and run.get('official')
                        and (completed-datetime.fromisoformat(target_at)).total_seconds() >= 120)):
                    raise ValueError('竞价轮次已过期，未采用随后行情')
                if bundles:
                    verified_codes = [code for code in ordered if (quotes.get(code) or {}).get('opening_print')]
                    contexts = for_stocks(bundles[0], verified_codes, completed)
                items, report = build_auction(list(ordered.values()), quotes, contexts, completed, top_n, daily=daily)
                run.update(auctionCandidates=items, auctionAssessment=report, candidates=items,
                    primaryObjective='opening_auction_selection', status='completed_observations',
                    recommendationPolicy={'version':'opening-auction-v1', 'validationStatus':'unvalidated_rules'},
                    message=f'09:25集合竞价核实{report["validatedPrintCount"]}只成交，精选{len(items)}只。')
                quality.update(deep_research_count=report['validatedPrintCount'], opening_evidence=report,
                    quote_coverage={'requested':len(ordered),'fresh':report['validatedPrintCount'],
                                    'missing':len(ordered)-report['validatedPrintCount']})
                run['cutoff_at'] = run['delivery']['decision_at'] = completed.isoformat()
                run['delivery']['expires_at'] = completed.replace(hour=9,minute=30,second=0,microsecond=0).isoformat()
                return
            if target_at and run.get('official') and (completed-datetime.fromisoformat(target_at)).total_seconds() >= 120:
                raise ValueError('错过计划时点，不使用后续行情补造盘前推荐')
            if opening_phase(completed) is None:
                raise ValueError('开盘预案窗口已结束，请刷新获取盘中信号')
            packet = build_premarket_candidates(queued, daily, quotes, completed,
                                               top_n=top_n, contexts=contexts)
            run.update(packet)
            assessment = run['premarketAssessment']
            assessment['overnightSeedCount'] = quality.get('overnight_seed_count', 0)
            assessment['snapshotUsage'] = 'stock_directory_and_research_priority_only'
            run.update(primaryObjective='previous_session_to_opening_conditional_plan',
                candidates=[], profileCandidates={key: [] for key in ('conservative','regular','aggressive')},
                scoreVersion=SCORE_VERSION, status='completed_observations',
                message=f'本轮形成{len(run["premarketCandidates"])}只集合竞价/开盘条件推荐；以昨夜已完成数据为基准，竞价撮合待核验。')
            # This is a separate evidence contract; it never weakens intraday admission.
            run['recommendationPolicy'] = {'version': assessment['version'],
                'missingPolicy': 'previous_session_plan_with_explicit_quote_gaps',
                'minuteRequired': False, 'validationStatus': 'rules_unvalidated'}
            quality['opening_evidence'] = assessment
            quality['deep_research_count'] = len(daily)
            quality['minute_coverage'] = {'requested': 0, 'usable': 0, 'missing': 0,
                'required': False, 'reason': 'opening_uses_completed_previous_session'}
            quote_coverage = assessment.get('quoteCoverage') or {}
            quality['quote_coverage'] = {'requested': len(codes),
                'fresh': quote_coverage.get('freshCount', 0),
                'missing': quote_coverage.get('missing', 0),
                'providers': sorted({quote['source'] for quote in quotes.values() if quote.get('source')}),
                'meaning': 'ordinary quotes only; missing quotes do not verify auction matching'}
            quality['stageTimingsMs'][stage_name] = round((monotonic()-stage_started)*1000)
            run['cutoff_at'] = completed.isoformat()
            run['delivery']['decision_at'] = completed.isoformat()
            run['delivery']['expires_at'] = assessment['expiresAt']
            if target_at:
                run['delivery']['late_seconds'] = max(0, (completed-datetime.fromisoformat(target_at)).total_seconds())
            return
        # Historical minute backfill belongs to review/archive maintenance.
        # Timed scans only read that cache and fetch the current incremental page.
        # Batch fundamentals/events while preparing; never age the final quote
        # with vendor calls. Archives record observedAt independently of reports.
        from src.services.akshare_context import AkshareContextProvider, for_stock, for_stocks
        from .precision_policy import evaluate as evaluate_precision
        stage('fundamental_context', 48, '正在核验财务、业绩预告与解禁信息')
        provider = self.context_provider or AkshareContextProvider(self.yao.data_dir / 'akshare-context', clock=self.clock, timeout=25)
        bundles = fetch_batch('fundamental_context', lambda _: provider.collect(self.clock()), [None], 25)
        context_bundle = bundles[0] if bundles else {'tables': [], 'status': 'unavailable',
            'reason': '外部背景数据超时，保留缺口，不视为已核验'}
        target_at = run['delivery'].get('target_at')
        if run.get('official') and target_at:
            # Leave a bounded preparation window before the desired delivery;
            # only the last quote request waits for the target itself.
            research_at = datetime.fromisoformat(target_at)-timedelta(seconds=90)
            while (wait_seconds := (research_at-self.clock()).total_seconds()) > 0:
                self.sleeper(min(30, wait_seconds))
        if run.get('official') and run['delivery'].get('target_at'):
            # Early work only prepares history. Each target scans the whole pool
            # again so a newly active stock is not confined to yesterday's list
            # or the ten-minutes-old preparation list.
            snapshots = fetch_batch('final_snapshot', lambda _: self.yao._fetch_snapshot(), [None], 25)
            if not snapshots:
                raise ValueError('目标时点全市场行情请求超时或失败，本轮保留历史结果')
            snapshot = snapshots[0]
            snapshot_received_at = self.clock()
            frame = mainboard(snapshot)
            frame.attrs['captured_at'] = snapshot_received_at.isoformat()
            if frame.empty or (snapshot.attrs.get('stale') and not (
                    getattr(software_market, 'available', False) and snapshot.attrs.get('directory_complete'))):
                raise ValueError('目标时点全市场复核行情不可用，未用提前准备名单冒充本轮筛选')
            emotion = self._observe_market_emotion(frame, snapshot_received_at)
            queued = clean(research_queue(frame, now=self.clock(), previous_frame=previous_frame))
            self._research_coverage(quality, frame, queued)
            quality.update(self.yao._snapshot_meta(snapshot, point_in_time_ok=False))
            quality.update(snapshot_count=len(snapshot), mainboard_count=len(frame))
            new_items = [item for item in queued if item['code'] not in daily]
            daily.update(dict(fetch_batch('new_daily_history', history_for, new_items, 25)))
            quality.update(final_universe_refreshed=True, research_count=len(queued),
                           research_universe_count=len(frame), final_pool_checked_at=self.clock().isoformat(),
                           delivery_limit='目标前90秒启动全池复核；实际源时间、决策与延迟另记，不保证分钟数据秒级同步')
        # Archive the whole mainboard, never only the selected or rising stocks.
        # Reception time is an availability boundary, not a quote timestamp.
        theme_quote_frame = snapshot
        if getattr(software_market, 'available', False):
            if self.opportunity_research:
                stage('market_context', 53, '正在复用市场题材资讯并补齐沪深全A题材行情目录')
                def market_input(kind, deadline):
                    timeout = max(.1, min(8 if kind == 'context' else 11, deadline-monotonic()))
                    value = (software_market.theme_context(now=self.clock(), timeout=timeout) if kind == 'context'
                             else software_market.snapshot(include_all_a=True, timeout=timeout))
                    return kind, value
                market_inputs = dict(fetch_batch('market_inputs', market_input,
                    ['context', 'universe'], 12, deadline_aware=True, workers=2))
                market_context_packet = market_inputs.get('context') or {}
                universe = market_inputs.get('universe')
                if universe is not None and universe.attrs.get('directory_complete'):
                    theme_quote_frame = universe
                quality['themeUniverse'] = {'scope': theme_quote_frame.attrs.get('universe_scope', 'mainboard_fallback'),
                    'count': len(theme_quote_frame), 'complete': bool(theme_quote_frame.attrs.get('directory_complete'))}
            stage('market_breadth', 53, '正在补强全主板实际报价时间与市场广度')
            theme_quote_frame = software_market.enrich_snapshot_quotes(theme_quote_frame,
                timeout=budget_for('market_breadth', 12),
                deadline=scan_deadline-quote_reserve-archive_reserve, clock=self.clock,
                include_all_a=self.opportunity_research)
            frame = mainboard(theme_quote_frame)
            emotion = self._observe_market_emotion(frame, self.clock())
            quality['marketQuoteEnrichment'] = frame.attrs.get('market_quote_enrichment', {})
        if self.opportunity_research:
            from .opportunity_discovery import hot_stock_seeds, prioritize_hot_stocks
            # Freeze cross-sectional heat now. Slow theme/flow requests cannot
            # refresh a quote or erase a leader already seen during this scan.
            heat_seeds = hot_stock_seeds(frame, self.clock(), research_queue_limit(len(frame)))
            from .market_context import build_market_brief, event_candidate_codes, prioritize_market_queue
            quality['marketContext'] = {key: {name: (market_context_packet.get(key) or {}).get(name)
                for name in ('status', 'source', 'sourceTime', 'observedAt', 'gaps')}
                for key in ('events', 'funds', 'news')}
            stage('theme_discovery', 54, '正在核验热门题材、成分强度和此前每日反馈')
            previous_ids = list(dict.fromkeys(str(theme['id'])
                for board in theme_context.get('history', [])[:3]
                for theme in board.get('themes', []) if theme.get('selected') and theme.get('id')))
            theme_packets = fetch_batch('theme_discovery',
                lambda _, deadline: (self.theme_fetcher or fetch_theme_market)(
                    self.clock(), deadline, self.yao.data_dir, include_ids=previous_ids,
                    quote_rows=clean(theme_quote_frame.to_dict('records'))),
                [None], 22, deadline_aware=True, workers=1)
            run['themeBoard'] = build_theme_board(theme_packets[0] if theme_packets else {}, self.clock(),
                history=theme_context.get('history'), feedback=theme_context.get('feedback'))
            quality['themeDiscovery'] = {key: run['themeBoard'].get(key)
                for key in ('status', 'source', 'sourceTime', 'asOf', 'gaps', 'selection')}
        # Quote enrichment changes the evidence available for INITIAL ranking,
        # not only market breadth. Rebuild the full queue and prepare new names.
        prepared_codes = {row['code'] for row in queued}
        flow_discovery, discovery_membership = {}, None
        if self.opportunity_research and not self.sector_fetcher:
            from .sector_fund_evidence import prepare_sector_membership
            from .fund_flow_discovery import fetch_flow_snapshot, build_flow_discovery
            stage('flow_discovery', 54, '正在从全市场资金流向发现行业及个股')
            try:
                discovery_membership = prepare_sector_membership(
                    frame['code'].astype(str).tolist(), self.clock(), self.yao.data_dir,
                    timeout=budget_for('flow_membership', 10), snapshot=snapshot)
                packets = fetch_batch('flow_snapshot',
                    lambda _, deadline: fetch_flow_snapshot(self.clock(), deadline),
                    [None], 15, deadline_aware=True)
                packet = packets[0] if packets else {}
                flow_discovery = build_flow_discovery(packet.get('rows') or [],
                    *discovery_membership, self.clock())
                quality['flowDiscovery'] = {key: value for key, value in packet.items() if key != 'rows'}
                quality['flowDiscovery']['eligibleResearchCount'] = len(flow_discovery)
            except Exception as exc:
                quality['flowDiscovery'] = {'status': 'unavailable',
                    'reasonCodes': [type(exc).__name__], 'eligibleResearchCount': 0}
        discovery_at = self.clock()
        frame.attrs['captured_at'] = discovery_at.isoformat()
        # Context lookup is local and bounded; it does not trigger a per-stock
        # news request. Unknown event coverage is not an exclusion condition.
        discovery_contexts = for_stocks(context_bundle, frame['code'].astype(str), discovery_at) if self.opportunity_research else {}
        queued = clean(research_queue(frame, now=discovery_at, previous_frame=previous_frame,
                                      catalysts=discovery_contexts, flow_discovery=flow_discovery))
        if self.opportunity_research and run['themeBoard'].get('status') == 'observed':
            queued = prioritize_theme_queue([*queued, *clean(frame.to_dict('records'))],
                run['themeBoard'], research_queue_limit(len(frame)))
        if self.opportunity_research and market_context_packet:
            # Existing mainboard policy remains; event links seed research even
            # when a whole-market concept index is incomplete.
            combined = {}
            for row in [*queued, *clean(frame.to_dict('records'))]:
                combined.setdefault(str(row['code']), row)
            queued = prioritize_market_queue(list(combined.values()), market_context_packet,
                self.clock(), research_queue_limit(len(frame)))
            quality['marketContext']['eventSeedCount'] = len(event_candidate_codes(market_context_packet, self.clock()))
        if self.opportunity_research:
            queued = clean(prioritize_hot_stocks(queued, heat_seeds, research_queue_limit(len(frame))))
            run['marketHeatEvidence'] = {row['code']: row['marketHeatEvidence'] for row in heat_seeds}
            quality['marketHeatDiscovery'] = {'researchOnly': True, 'count': len(heat_seeds),
                'codes': [row['code'] for row in heat_seeds]}
            try:
                quality['discoverySnapshotSaved'] = discovery_store.save(frame, discovery_at)
            except (OSError, ValueError, TypeError):
                quality['discoverySnapshotSaved'] = False
        self._research_coverage(quality, frame, queued)
        newly_queued = [row for row in queued if row['code'] not in daily]
        if newly_queued:
            daily.update(dict(fetch_batch('fresh_queue_daily_history', history_for, newly_queued, 25)))
        quality['selectionInputFreshness'] = {
            'version': 'fresh-selection-inputs-v1', 'rebuiltAfterWholeMarketQuotes': True,
            'freshRankedCount': sum((row.get('selectionEvidence') or {}).get('status') == 'observed' for row in queued),
            'directoryOnlyCount': sum((row.get('selectionEvidence') or {}).get('status') != 'observed' for row in queued),
            'newQueueCodes': sorted({row['code'] for row in queued}-prepared_codes),
            'newDailyRequested': len(newly_queued),
            'sourceTimePolicy': 'each_input_own_provider_clock_max30s_no_retimestamping'}
        run['marketEmotion'] = emotion
        run['marketEmotionPanel'] = emotion
        all_queued = queued
        all_codes = [row['code'] for row in all_queued]
        # Readiness is per stock. One unprepared symbol must not disable the
        # fully evidenced minute path for every other stock in this scan.
        from .scan_routing import partition_queue
        preparation = read_preparation_status(self.yao.data_dir/'minute_history', self.clock())
        # Routing and evidence must refer to the same completed minute. Daily
        # collection may have crossed a boundary since the scan was started.
        minute_cutoff = self.clock().replace(second=0, microsecond=0)
        minute_queued, daily_queued, routing = partition_queue(all_queued, preparation, minute_cutoff,
            force_intraday=self.selection_mode == 'intraday')
        if self.opportunity_research:
            # Twenty prior sessions are a model feature requirement, not a
            # prerequisite to observe today's genuine start. Current-page-only
            # requests retain the existing global deadline and never backfill.
            routing['earlyMinuteResearchCount'] = len(daily_queued)
            routing['currentMinuteRequestedCount'] = len(all_queued)
            routing['earlyHistoryRequirement'] = 'current_verified_path; historical_baselines_optional'
            minute_queued = list(all_queued)
        quality['stockRouting'] = routing
        run['historyPreparationCodes'] = all_codes
        run['primarySelectionMode'] = ('mixed_intraday_and_daily_observation' if minute_queued and daily_queued
                                       else 'intraday' if minute_queued else 'daily_observation')
        codes = all_codes
        # Context tables, theme breadth and saved reminders can be large. Finish
        # this work BEFORE the final quotes, so it cannot consume their 30s TTL.
        stage('context_evaluation', 55, '正在整理事件、行业背景及历史复盘提醒')
        prepared_reminders = read_observation_reminders_batch(self.db, codes, self.clock())
        prepared_context = {}
        prepared_research = {}
        for code in codes:
            at = self.clock()
            prepared_context[code] = discovery_contexts.get(code) or for_stock(context_bundle, code, at)
            prepared_research[code] = {
                'C': event_factor(prepared_context[code], at),
                'G': (daily.get(code) or {}).get('characterFactor', {}),
                'E': emotion,
                'H': theme_factor(frame, code, at, received_at=snapshot_received_at),
            }
        if not minute_queued:
            # Daily observations still see the whole-market collection above.
            # They never fill an empty formal list or inherit its eligibility.
            self._await_target(run)
            stage('final_quotes', 88, '正在核验日线观察报价；正式主榜等待完整证据')
            batches = fetch_batch('final_quotes', self._quotes,
                [all_codes[start:start+20] for start in range(0, len(all_codes), 20)], 15)
            quotes = {code: quote for batch in batches for code, quote in batch.items()}
            quality['minute_coverage'] = {'requested': 0, 'usable': 0, 'missing': 0,
                'required': True, 'deferredToDailyObservation': len(daily_queued),
                'reason': 'no_prepared_stock_primary_empty_daily_observation_only'}
            run['controls'] = []
            publish_daily(daily_queued, prepared_context, quotes, self.clock(), standalone=True)
            return
        queued = minute_queued
        codes = [row['code'] for row in queued]
        prepared_sectors = discovery_membership
        stage('sector_membership', 57, '正在读取分钟研究股票的行业成分')
        if not self.sector_fetcher and prepared_sectors is None:
            from .sector_fund_evidence import prepare_sector_membership
            try:
                prepared_sectors = prepare_sector_membership(codes, self.clock(), self.yao.data_dir,
                    timeout=budget_for('sector_membership', 10), snapshot=snapshot)
            except Exception:
                pass
        # Freeze the last completed-minute boundary once. Acquire the final
        # stock window BEFORE S/F so refreshing stock prices cannot invalidate
        # otherwise usable sector and fund observations from a different window.
        quality['factorCutoffAt'] = minute_cutoff.isoformat()
        def minutes_for(item, deadline):
            try:
                from .minute_history import fetch_bar_evidence
                kwargs = {} if self.minute_fetcher else {'software_count':240, 'backfill':False, 'deadline':deadline}
                packet = (self.minute_fetcher or fetch_bar_evidence)(
                    item['code'], minute_cutoff, self.yao.data_dir/'minute_history', **kwargs)
                return item['code'], {**packet, 'requestedCutoffAt':minute_cutoff.isoformat()}
            except Exception as exc:
                return item['code'], {'metrics': {}, 'requestedCutoffAt':minute_cutoff.isoformat(),
                    'baselineStatus':'current_minutes_unavailable',
                    'reasonCodes':['minute_provider_failed'],
                    'gaps':['分钟行情未取得（'+type(exc).__name__+'）；不以全天涨幅/快照量比代替即时信号']}
        stage('minute_evidence', 60, '正在刷新已完成分钟；历史缺口交由盘后归档补齐')
        from .strategy_market import fetch_strategy_paths, strategy_path_ready
        strategy_market = {**strategy_window(minute_cutoff), 'stocks': {}, 'benchmark': {}}
        strategy_context = getattr(self, '_strategy_context', {})
        activity_required = strategy_context.get('activityRequired', True)
        activity_codes = set(codes) if activity_required else set()
        collect_paths = (self.opportunity_research and strategy_market['windowReady']
                         and self.minute_fetcher is None and software_market.available
                         and strategy_context.get('id', 'all') != 'trend_space')
        board = run.get('themeBoard') or {}
        # Fetch independent index and peer observations while candidate minute bars
        # are loading. Both feeds use the already frozen cutoff and delivery budget.
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='strategy-peer-paths') as pool:
            peer_job = None
            if collect_paths:
                deadline = monotonic() + budget_for('strategy_peer_paths', 12)
                peer_job = pool.submit(fetch_strategy_paths, codes, board, minute_cutoff, {}, deadline,
                                       peers_only=True, require_candidate_activity=activity_required)
            intraday = dict(fetch_batch('minute_evidence', minutes_for, queued, 30, deadline_aware=True))
            if peer_job is not None:
                try:
                    _merge_strategy_evidence(strategy_market, peer_job.result(), minute_cutoff, activity_codes)
                except (ValueError, TypeError, OSError) as exc:
                    strategy_market['peerCollectionError'] = type(exc).__name__
        quality['minute_refresh_count'] = len(intraday)
        for code in codes:
            intraday.setdefault(code, {'metrics': {}, 'requestedCutoffAt':minute_cutoff.isoformat(),
                'baselineStatus':'current_minutes_unavailable',
                'reasonCodes':[quality['stageMissingReasons'].get('minute_evidence','minute_provider_failed')],
                'gaps':['分钟证据请求超时或失败；本轮不以缺失数据推断信号']})
        # Verify identities before deriving S/F. Verification of metadata alone
        # cannot resurrect features that were omitted while lineage was unknown.
        if not self.minute_fetcher:
            stage('minute_identity', 66, '正在独立核验分钟身份并重算固定截止窗口')
            early_verification = self._verify_archived_quotes(codes, self.clock(),
                timeout=budget_for('minute_identity', 10), lineage_cutoff=minute_cutoff)
            verified_codes = list(early_verification.pop('lineages'))
            from .minute_history import read_bar_evidence
            def recalculate(code):
                packet = read_bar_evidence(code, minute_cutoff, self.yao.data_dir/'minute_history')
                return code, {**packet, 'requestedCutoffAt': minute_cutoff.isoformat()}
            intraday.update(dict(fetch_batch('verified_minute_features', recalculate, verified_codes, 6)))
            quality['initialMinuteVerification'] = early_verification
        from .sector_fund_evidence import fetch_sector_batch, fetch_fund_evidence
        from .flow_collection import flow_candidate_priority, flow_collection_order
        flow_priority_codes = (flow_candidate_priority(codes, intraday, minute_cutoff)
                               if self.opportunity_research else list(codes))
        sector_fetch = self.sector_fetcher or fetch_sector_batch
        stage('sector_fund_evidence', 72, '正在并行核验同一完成分钟的板块与资金证据')
        sector_partial, sector_errors = {}, []
        flow_minutes = dict(intraday)
        sector_lock = Lock()
        def collect_sector(code, packet):
            with sector_lock:
                sector_partial[code] = packet
        def collect_flow_minutes(code, packet):
            with sector_lock:
                # Candidate evidence already passed its independent lineage
                # verification. Retain it while adding exact older-end windows
                # needed by other candidates in the same sector.
                if code in intraday:
                    flow_minutes[code] = {**intraday[code], 'flowAmountWindowsByEnd': {
                        **(flow_minutes.get(code, {}).get('flowAmountWindowsByEnd') or {}),
                        **(packet.get('flowAmountWindowsByEnd') or {})}}
                else:
                    flow_minutes[code] = packet
        def sectors_for(_, deadline):
            try:
                return sector_fetch(flow_priority_codes,intraday,minute_cutoff,self.yao.data_dir,
                    **({'prepared':prepared_sectors, 'deadline':deadline,
                        'timeout':max(0,deadline-monotonic()), 'on_result': collect_sector,
                        'on_minutes': collect_flow_minutes if self.opportunity_research else None}
                       if not self.sector_fetcher else {}))
            except Exception as error:
                with sector_lock:
                    sector_errors.append(type(error).__name__)
                return {}
        def funds_for(code, deadline):
            cutoff = (intraday.get(code) or {}).get('asOf')
            if self.opportunity_research and not cutoff:
                cutoff = minute_cutoff.isoformat()
            if not cutoff:
                return code, {'metrics':{}, 'reasonCodes':['stock_minute_missing'],
                              'gaps':['个股分钟截止时点缺失，未计算资金因子']}
            return code, (self.fund_fetcher or fetch_fund_evidence)(code,cutoff,
                **({'deadline':deadline} if not self.fund_fetcher else {}))
        fund_codes = (flow_collection_order(flow_priority_codes, *(prepared_sectors or ({}, {})))
                      if self.opportunity_research else fund_collection_order(codes, intraday))
        quality['fundCollectionOrder'] = {'policy':('verified_current_30m_candidates_then_complete_sector_membership_v2'
            if self.opportunity_research else 'viable_minute_conditions_first_v1'),
            'requestedCodes':fund_codes, 'formalEligibilityGranted':False,
            'priorityCandidateOrder': flow_priority_codes,
            'meaning':('优先已有新鲜完整30分钟成交额证据的候选行业，资金与同行分钟共用次序；不按涨速或资金正负挑同行，完整成分分母不变'
                if self.opportunity_research else '分钟条件仅决定采集次序，不授予入选资格')}
        # S and F both depend only on the already-frozen stock window. Serial
        # collection lets a slow sector consume the fund budget despite a healthy
        # fund feed. Both retain their own bounded workers and the same global
        # deadline, leaving the final quote reserve untouched.
        shared_evidence_budget = budget_for('parallel_evidence', 40)
        shared_evidence_deadline = monotonic()+shared_evidence_budget
        paths = {code: packet.pop('strategyMinutePath') for code, packet in intraday.items()
                 if packet.get('strategyMinutePath')}
        if self.opportunity_research and strategy_market['windowReady']:
            _merge_strategy_evidence(strategy_market, {'stocks': paths}, minute_cutoff, activity_codes)
        quality['parallelEvidenceCollection'] = {'enabled': True,
            'sharedCutoffAt': minute_cutoff.isoformat(), 'stageTimingsMs': {},
            'sharedDeadlineAt': (self.clock()+timedelta(seconds=shared_evidence_budget)).isoformat(),
            'archiveReserveSeconds': archive_reserve, 'quoteReserveSeconds': quote_reserve,
            'meaning': '板块与资金独立并行采集；各阶段耗时重叠，不可相加'}
        def collect_parallel(name, fetch, items, timeout, workers):
            began = monotonic()
            try:
                return fetch_batch(name, fetch, items, timeout, deadline_aware=True, workers=workers,
                                   shared_deadline=shared_evidence_deadline if self.opportunity_research
                                   else min(shared_evidence_deadline, began+timeout))
            finally:
                quality['parallelEvidenceCollection']['stageTimingsMs'][name] = round((monotonic()-began)*1000)
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix='scan-aligned-evidence') as pool:
            market_job = None
            if collect_paths:
                covered = {code for code, path in strategy_market['stocks'].items()
                           if strategy_path_ready(path, require_activity=code in activity_codes)}
                need_index = not strategy_path_ready(strategy_market['benchmark'], benchmark=True)
                market_job = pool.submit(fetch_strategy_paths, codes, board, minute_cutoff, covered,
                                         min(shared_evidence_deadline, monotonic()+10), benchmark=need_index,
                                         require_candidate_activity=activity_required)
            fund_job = pool.submit(collect_parallel, 'fund_evidence', funds_for, fund_codes,
                                   40 if self.opportunity_research else 20, 8)
            sector_job = pool.submit(collect_parallel, 'sector_evidence', sectors_for, [None], 40, 1)
            sector_packets, fund_packets = sector_job.result(), fund_job.result()
            if market_job is not None:
                try:
                    _merge_strategy_evidence(strategy_market, market_job.result(), minute_cutoff, activity_codes)
                except (ValueError, TypeError, OSError) as exc:
                    strategy_market['collectionError'] = type(exc).__name__
        if self.opportunity_research:
            run['strategyMarketEvidence'] = strategy_market
        with sector_lock:
            sectors = dict(sector_partial)
            errors = list(sector_errors)
        sectors.update(sector_packets[0] if sector_packets else {})
        quality['sectorCollection'] = {'requested': len(codes), 'returned': len(sectors),
            'partialResultsRetained': bool(sectors) and (not sector_packets or bool(errors)),
            'usable': sum((packet.get('metrics') or {}).get('sector_return_5m_pct') is not None
                          for packet in sectors.values()),
            'providerErrors': errors, 'missing': len(codes)-len(sectors)}
        funds = dict(fund_packets)
        sector_flows = {}
        if self.opportunity_research:
            from .fund_flow_evidence import compute_sector_flows
            from .fund_flow_archive import archive_fund_packets
            archive_budget = budget_for('fund_flow_archive', archive_reserve, reserve=quote_reserve)
            funds, quality['fundFlowArchive'] = archive_fund_packets(
                funds, minute_cutoff, self.yao.data_dir/'fund_flow_history', clock=self.clock,
                timeout=1, deadline=monotonic()+archive_budget)
            members, peers = prepared_sectors or ({}, {})
        stage('fund_evidence', 80, '板块与资金采集完成；缺失因子将如实标记')
        quality['fundCollection'] = {
            'requested': len(fund_codes), 'candidateCount': len(codes), 'returned': len(funds),
            'legacy3mUsable': sum(finite((packet.get('metrics') or {}).get('main_net_flow_3m')) is not None
                          for packet in funds.values()),
            'unfinished': len(fund_codes)-len(funds),
            'reasonCounts': dict(Counter(reason for packet in funds.values()
                                         for reason in set(packet.get('reasonCodes') or []))),
            'meaning': '采集返回、旧3分钟字段与归档后同窗30分钟可核验数量分别统计；均不等于入选数量',
        }
        for code in codes:
            for name, packets in (('sector_evidence',sectors),('fund_evidence',funds)):
                packets.setdefault(code, {'metrics':{}, 'reasonCodes':[
                    quality['stageMissingReasons'].get(name,'provider_unavailable')],
                    'gaps':['行业或资金采集未完成；不把缺失当成负面信号']})
        if remaining() <= 0:
            raise ValueError('本轮采集达到全局时间上限，未用陈旧窗口生成新推荐')
        self._await_target(run)
        # Quotes are acquired LAST, so minute/history I/O cannot age the final price.
        stage('final_quotes', 88, '正在刷新最终报价并核验有效时间')
        # All selected-theme peers supply a common publication-time comparison,
        # including non-mainboard peers for theme breadth only. Researched names
        # retain first request priority; missing peers stay in the denominator.
        theme_peer_codes = list(dict.fromkeys(str(code)
            for theme in run.get('themeBoard', {}).get('themes', []) if theme.get('selected')
            for code in theme.get('memberCodes', [])))
        event_codes = event_candidate_codes(market_context_packet, self.clock()) if self.opportunity_research else []
        final_quote_codes = list(dict.fromkeys([*event_codes, *all_codes, *theme_peer_codes]))[:2000]
        quality['themeFeedbackQuoteCoverage'] = {'requested': len(final_quote_codes),
            'themeMembers': len(theme_peer_codes), 'limit': 2000, 'missingNotExcluded': True}
        quote_groups = [final_quote_codes[start:start+20] for start in range(0, len(final_quote_codes), 20)]
        quote_batches = fetch_batch('final_quotes', self._quotes, quote_groups, 15)
        quotes = {code: quote for batch in quote_batches for code, quote in batch.items()}
        verification = self._verify_archived_quotes(codes,self.clock(),quotes=quotes,
            timeout=min(10,remaining()),lineage_cutoff=minute_cutoff)
        # Preserve the received current-window values for the independent lane;
        # its own validator can distinguish verified today from tainted history.
        # The established model path still quarantines its entire feature vector.
        from copy import deepcopy
        opportunity_minutes = deepcopy(intraday) if self.opportunity_research else {}
        for code,lineage in verification.pop('lineages').items():
            intraday[code]['dataLineage'] = self._refresh_verified_lineage(
                intraday[code].get('dataLineage'),lineage)
            if code in opportunity_minutes:
                opportunity_minutes[code]['dataLineage'] = deepcopy(intraday[code]['dataLineage'])
            if intraday[code]['dataLineage'].get('status') == 'tainted':
                strategy_market['stocks'].pop(code, None)
                intraday[code].update(metrics={}, v11Inputs={})
                intraday[code].setdefault('gaps',[]).append('独立报价核验发现分钟价格或计算版本冲突，本轮隔离')
        quality['independentMinuteVerification'] = verification
        if self.opportunity_research:
            # The final quote check can quarantine a stock that is also a peer
            # of another candidate. Rebuild sector flow only after that check.
            for code, packet in opportunity_minutes.items():
                flow_minutes[code] = {**packet, 'flowAmountWindowsByEnd':
                    flow_minutes.get(code, {}).get('flowAmountWindowsByEnd') or {}}
            sector_flows = compute_sector_flows({code: members.get(code, {}) for code in codes}, peers,
                funds, flow_minutes, minute_cutoff, horizon=30)
            from .fund_flow_evidence import compute_stock_flow
            aligned_flows = {code: compute_stock_flow(packet, flow_minutes.get(code) or {}, minute_cutoff, horizon=30)
                             for code, packet in funds.items()}
            quality['fundCollection'].update(
                aligned30mObserved=sum(packet.get('status') == 'observed' for packet in aligned_flows.values()),
                candidate30mObserved=sum((aligned_flows.get(code) or {}).get('status') == 'observed' for code in codes),
                positive30mCount=sum(packet.get('status') == 'observed' and
                    (packet.get('metrics', {}).get('netFlowCny') or 0) > 0 for packet in aligned_flows.values()),
                windowReasons=dict(Counter(reason for packet in aligned_flows.values() for reason in packet.get('reasons') or [])),
                computedAfterFinalLineageVerification=True)
            quality['sectorFlowCollection'] = {'requested': len(codes),
                'observed': sum((sector_flows.get(code) or {}).get('status') == 'observed' for code in codes),
                'minimumPeers': 3, 'coverageRequiredPct': 80, 'horizonMinutes': 30,
                'computedAfterFinalLineageVerification': True}
        stage('evaluation', 94, '正在按证据规则筛选并整理候选')
        assessed = []
        researched = []
        run['profileCandidates'] = {key: [] for key in ('conservative', 'regular', 'aggressive')}
        run['precisionWatchlist'] = []
        for item in queued:
            code = item['code']
            quote = quotes.get(code) or {}
            state, gaps = validate_candidate(item, quote, self.clock(), slot)
            reminders = prepared_reminders.get(code, [])
            explanation = explain_candidate(item, quote, daily.get(code), intraday.get(code), self.clock(), slot,
                                            dict(snapshot.attrs),sector=sectors.get(code),funds=funds.get(code),v11=True)
            candidate = {**item, 'code':code, 'name':item.get('name',code),
                'model_version':SCORE_VERSION, 'modelVersion':SCORE_VERSION, 'horizon':'T 至 T+5',
                'status':state,
                'minuteSourceTime':(intraday.get(code) or {}).get('asOf'),
                'factorCutoffAt':minute_cutoff.isoformat(),
                'dataLineage':(intraday.get(code) or {}).get('dataLineage') or {'status':'unknown',
                    'reasonCodes':['minute_lineage_unavailable']},
                'industry':((sectors.get(code) or {}).get('sector')
                    or ((prepared_sectors or ({}, {}))[0].get(code)) or {}).get('name'),
                'stateLabel':{'conditional':'条件观察','premarket':'盘前观察','expired':'已过期','windvane':'不可买风向标','data_insufficient':'数据不足'}[state],
                'modelBranch':'量价结构条件观察', 'modelStatus':'evidence_rules_unvalidated',
                'scoreMeaning':'本地证据规则未校准为收益预测；无综合评分或胜率',
                'referencePrice':quote.get('price'), 'currentChange':quote.get('change_pct'), 'quote':quote,
                'features':{k:item.get(k) for k in ('price','amount','change_pct','turnover_rate','volume_ratio','rawRankSignal5d','modelStatus')},
                **explanation,
                'data_quality':{'gaps':list(dict.fromkeys(gaps + explanation['evidenceGaps']))},
                'risks':list(dict.fromkeys([*explanation['risks'], *gaps, *reminders])), 'observationReminders':reminders,
                'evidenceKeys':['indicatorEvidence','quote'], 'transition':'继续观察' if code in old else '新增观察',
                'decision_at':self.clock().isoformat(), 'sent_at':None, 'received_at':None}
            context = prepared_context[code]
            candidate['researchFactors'] = prepared_research[code]
            candidate['researchFactorStatus'] = {key: value.get('status', 'unavailable')
                                                for key, value in candidate['researchFactors'].items()}
            for key, label in (('C', '已披露事件'), ('G', '历史股性'), ('E', '市场情绪'), ('H', '题材扩散（影子）')):
                packet = candidate['researchFactors'][key]
                candidate['indicatorEvidence'].append({'key': 'research_' + key,
                    'label': label, 'value': packet.get('score'), 'unit': '分',
                    'source': packet.get('source'), 'asOf': packet.get('asOf'),
                    'status': packet.get('status', 'unavailable'),
                    'role': '研究因子', 'threshold': '事前证据规则；分数不是胜率'})
                candidate['data_quality']['gaps'].extend(packet.get('gaps') or [])
            candidate.update(score_v11(candidate, intraday.get(code), now=self.clock()))
            from .factor_experiments import annotate_factor_experiments
            annotate_factor_experiments(candidate)
            self._factor_availability(candidate, intraday.get(code))
            candidate.update(recommendationLogicVersion=SCORE_VERSION,evidenceVersion=VERSION)
            candidate['algorithmContractId'] = run['algorithm']['contractId']
            candidate['rankMeaning'] = 'V1.2分阶段规则排序；成熟样本通过验证后才使用学习模型，分数与数据覆盖均非胜率'
            candidate['data_quality'].update(confidence=candidate['dataConfidence'],
                                              historicalCoverageDays=candidate['historicalCoverageDays'],
                                              priceHistoricalCoverageDays=candidate['priceHistoricalCoverageDays'],
                                              confidenceStatus=candidate['confidenceStatus'])
            candidate['precisionDecision'] = evaluate_precision(
                candidate, context, daily.get(code))
            candidate['primaryAdmission'] = candidate['precisionDecision']['primaryAdmission']
            candidate['data_quality']['executionQuoteData'] = candidate['precisionDecision']['executionQuoteData']
            if candidate['precisionDecision']['executionQuoteData']['status'] != 'complete':
                message = '前收盘或供应商涨跌停价缺失/冲突；未开放正式交易候选资格'
                candidate['data_quality']['gaps'].append(message)
                candidate['evidenceGaps'].append(message)
            candidate['dailyLastClose'] = ((daily.get(code) or {}).get('metrics') or {}).get('last_close')
            candidate['dailyPreviousSession'] = (daily.get(code) or {}).get('previousSession')
            candidate['data_quality']['gaps'] = list(dict.fromkeys(
                candidate['data_quality']['gaps'] + candidate['precisionDecision']['sourceContext']['gaps']))
            researched.append(candidate)
            if state=='windvane':
                run['windvanes'].append(candidate)
            elif candidate['evidenceEligible']:
                assessed.append(candidate)
            else:
                candidate.update(status='evidence_insufficient', stateLabel='证据不足未入选')
                run['evidenceInsufficient'].append(candidate)
        from .decision_policy import annotate_portfolio, allocate_portfolio
        for candidate, annotated in zip(researched, annotate_portfolio(researched)):
            candidate.update(annotated)
        ordered = sorted(assessed, key=lambda candidate: (
            candidate.get('finalScore') is None,
            -(candidate.get('finalScore') or 0), evidence_order(candidate)))
        from .signal_learning import SignalLearningService
        learning = SignalLearningService(self.yao.data_dir)
        ordered = learning.rank_candidates(ordered, self.clock())
        from .entry_execution_policy import annotate_entry_plans
        ordered = annotate_entry_plans(ordered, self.clock(), self.yao.data_dir,
            calendar_provider=learning.calendar_provider)
        if is_morning:
            morning_order = learning.rank_morning_candidates(ordered, self.clock(), slot=slot)
            # T0 describes the independent direction study. Its order and
            # research admission must not replace the executable T+1 order.
            morning_by_code = {candidate['code']: candidate for candidate in morning_order}
            ordered = [morning_by_code.get(candidate['code'], candidate) for candidate in ordered]
            run['morningResearch'] = morning_order
            run['morningAssessment'] = {
                'taskId': MORNING_TASK_ID, 'queue': morning_queue(slot, objective_at),
                'learningStatuses': sorted({p['morningSignal'].get('learningStatus', 'rules_unvalidated') for p in ordered}),
                'meaning': '上午到收盘仅为方向研究；新买入的正式候选还须独立通过T+1可执行净收益模型和冻结买点检查，未验证模型仅保留研究'}
        ranked_by_code = {candidate['code']: candidate for candidate in ordered}
        researched = [ranked_by_code.get(candidate['code'], candidate) for candidate in researched]
        run['precisionResearch'] = ordered  # Keep nonselected controls for later comparisons.
        limit = min(5, max(0, int(top_n)))
        run['profilePortfolioPolicies'] = {}
        for profile in run['profileCandidates']:
            # Traverse all eligible names before applying the user count cap,
            # so an industry cap cannot hide a later independent industry.
            allocation = allocate_profile_candidates(ordered, profile, limit)
            run['profileCandidates'][profile] = allocation['candidates']
            run['profilePortfolioPolicies'][profile] = allocation['policy']
        run.setdefault('adaptive', {})['portfolioPolicy'] = run['profilePortfolioPolicies']['regular']
        run['portfolioPolicy'] = run['profilePortfolioPolicies']['regular']
        run['candidates'] = run['profileCandidates']['regular']
        run['precisionWatchlist'] = [p for p in ordered
            if any(not d['entryEligible'] for d in p['precisionDecision']['profiles'].values())]
        for rank, candidate in enumerate(run['candidates'], 1):
            candidate['rank'] = rank
        quality['evidence_screen'] = {'researched': len(queued), 'supported':len(assessed),
                                      'insufficient':len(run['evidenceInsufficient']),
                                      'windvanes':len(run['windvanes'])}
        quality['deep_research_count'] = len(researched)
        quality['independent_evidence'] = {'logic_version':SCORE_VERSION,'evidence_version':VERSION,
            'history_20d_ready':sum((intraday.get(code) or {}).get('historyDays')==20 for code in codes),
            'sector_confirmed':sum(bool((sectors.get(code) or {}).get('confirmed')) for code in codes),
            'fund_source_available':sum(bool((funds.get(code) or {}).get('metrics')) for code in codes),
            'required_for_intraday':'有效实时报价、正常交易、20日同刻双历史和关键因子完整；分档价格纪律与事件风险均须通过'}
        quality['execution_quote_coverage'] = {
            'requested': len(researched),
            'complete': sum(p['precisionDecision']['executionQuoteData']['status'] == 'complete' for p in researched),
            'missingFields': {field: sum(field in p['precisionDecision']['executionQuoteData']['missingFields']
                                        for p in researched)
                              for field in ('pre_close', 'limit_up', 'limit_down')},
            'conflicting': sum(bool(p['precisionDecision']['executionQuoteData']['conflicts']) for p in researched),
        }
        quality['research_factors'] = {
            'event_observed': sum(p['researchFactorStatus']['C'] == 'observed' for p in researched),
            'character_observed': sum(p['researchFactorStatus']['G'] == 'observed' for p in researched),
            'market_emotion_status': emotion.get('status', 'unavailable'),
            'social_sentiment_status': 'not_connected',
            'theme_observed': sum(p['researchFactorStatus']['H'] == 'observed' for p in researched),
            'validation_status': 'rules_unvalidated',
        }
        quality['precision_policy'] = {'version': run['algorithm']['entryPolicyVersion'], 'status': 'rules_unvalidated',
            'profile_counts': {key: len(value) for key, value in run['profileCandidates'].items()},
            'watch_count': len(run['precisionWatchlist']), 'context_completed_at': context_bundle.get('completedAt')}
        run['marketSummary']='主推荐须通过分钟来源、量价历史、同窗板块与资金、市场广度、分档风险、冻结买点和T+1可执行净收益模型检查；上午当日收盘任务仅评估方向。条件不足可为空。次日潜伏与延续单列研究，不补入主推荐，规则分不代表概率。'
        run['status']='completed_observations' if any(run['profileCandidates'].values()) else 'no_candidates_with_coverage_limits'
        def finish_profiles():
            self._finish_quotes(run, quality)
            # Re-evaluate the same persisted trigger against completion time
            # and the surviving quote. This cannot reset its original band.
            annotate_entry_plans(run.get('precisionResearch', []), self.clock(), self.yao.data_dir,
                calendar_provider=learning.calendar_provider)
            # Completion can remove stale quotes or whole profiles; recompute
            # weights only from the surviving, model-admitted candidates.
            for profile, rows in run['profileCandidates'].items():
                for row in rows:
                    row['primaryAdmission'] = evaluate_primary_admission(row, self.clock())
                allocation = allocate_portfolio([row for row in rows
                    if row['primaryAdmission']['eligible'] and is_entry_eligible(row, profile)])
                run['profileCandidates'][profile] = allocation['candidates']
                run['profilePortfolioPolicies'][profile] = allocation['policy']
            run['candidates'] = run['profileCandidates']['regular']
            run['portfolioPolicy'] = run['profilePortfolioPolicies']['regular']
            run.setdefault('adaptive', {})['portfolioPolicy'] = run['portfolioPolicy']
            if not any(run['profileCandidates'].values()) and run['status'] == 'completed_observations':
                run['status'] = 'no_candidates_with_coverage_limits'
            quality['precision_policy']['profile_counts'] = {
                profile: len(rows) for profile, rows in run['profileCandidates'].items()}
            for rank, candidate in enumerate(run['candidates'], 1):
                candidate['rank'] = rank
            expiry = []
            for rows in run['profileCandidates'].values():
                for row in rows:
                    quote = row.get('quote') or {}
                    stamp = datetime.fromisoformat(quote.get('provider_timestamp') or quote['source_time'])
                    expiry.append(stamp + timedelta(seconds=30))
            run['delivery']['expires_at'] = min(expiry).isoformat() if expiry else None
        finish_profiles()
        # T+1 has its own objective. Freeze it after the final quote/entry check,
        # with source freshness rechecked at completion, never backfill a slot.
        from .next_day_watch import build_next_day_watchlist
        reviewable = run['status'] in {'completed_observations', 'no_candidates_with_coverage_limits'}
        next_day = build_next_day_watchlist(researched if reviewable else [], self.clock(), top_n=top_n)
        next_research = learning.rank_next_day_candidates(next_day['researchCandidates'], self.clock())
        from .history_preparation import read_preparation_status
        preparation = read_preparation_status(self.yao.data_dir/'minute_history', self.clock())
        run['historyPreparation'] = {key: preparation.get(key) for key in
            ('status', 'ready', 'requested', 'pending', 'updatedAt', 'targetSession', 'baselineClock', 'reason')}
        run['historyPreparation']['message'] = (
            f"已核验{preparation.get('ready', 0)}/{preparation.get('requested', len(codes))}只股票的20日同刻历史窗口；"
            + ('等待后台准备。' if preparation.get('status') in ('not_prepared', 'stale')
               else '待补缺口将在后续后台批次继续处理。'))
        from .morning_task import morning_readiness
        from .local_algorithm import is_research_eligible
        run['morningReadiness'] = morning_readiness(learning, self.clock(),
            current_candidates=researched if is_morning else None,
            current_queue=morning_queue(slot, objective_at) if is_morning else None,
            current_data_eligibility=[is_research_eligible(row) for row in researched] if is_morning else None)
        if daily_queued:
            publish_daily(daily_queued, prepared_context, quotes, self.clock())
        # Model/readiness checks and observation building can take time. All
        # potentially slow tail work must precede the final admission check.
        finish_profiles()
        reviewable = run['status'] in {'completed_observations', 'no_candidates_with_coverage_limits'}
        completion_at = self.clock()
        for candidate in researched:
            candidate['primaryAdmission'] = evaluate_primary_admission(candidate, completion_at)
        quality['primary_admission'] = {
            'version': policy_contract()['version'],
            'evidence_passed': sum(p['primaryAdmission']['eligible'] for p in researched),
            'primary_count': len(run['candidates']),
            'reasonCounts': {reason: sum(reason in (p['primaryAdmission']['reasons'] +
                p['primaryAdmission']['missingReasons']) for p in researched)
                for reason in sorted({reason for p in researched for reason in
                    p['primaryAdmission']['reasons'] + p['primaryAdmission']['missingReasons']})}}
        run['nextDayResearch'] = next_day['nextDayResearch']
        # The final timestamp is set after all remaining scan work. Keep the
        # learned order and frozen signals until that timestamp is available.
        run['_nextDayRanking'] = [(row['code'], row['nextDaySignal']) for row in next_research]
        run['_nextDayLimit'] = limit
        quality['factorAvailability'] = {key:{
            'observed':sum(bool((p.get('factorAvailability',{}).get(key) or {}).get('available')) for p in researched),
            'missing':sum(not bool((p.get('factorAvailability',{}).get(key) or {}).get('available')) for p in researched),
            'missingReasons':sorted({reason for p in researched
                for reason in ((p.get('factorAvailability',{}).get(key) or {}).get('reasonCodes') or [])})}
            for key in ('M','V','T','F','W','S','B','C','G','E','H','L')}
        if reviewable:
            if run['candidates']:
                run['status'] = 'completed_observations'
            else:
                run['status'] = 'no_candidates_with_coverage_limits'
        selected_codes = {candidate['code'] for candidate in run['candidates']}
        run['controls'] = [candidate for candidate in researched if candidate['code'] not in selected_codes]
        run['scoreVersion'] = SCORE_VERSION
        quality['v11_scoring'] = {'version':SCORE_VERSION,'status':'uncalibrated_rules',
            'complete_20d':sum((intraday.get(code) or {}).get('historyDays')==20 for code in codes),
            'price_complete_20d':sum((intraday.get(code) or {}).get('priceHistoryDays')==20 for code in codes),
            'low_5_19d':sum(5 <= ((intraday.get(code) or {}).get('historyDays') or 0) < 20 for code in codes),
            'insufficient_under_5d':sum(((intraday.get(code) or {}).get('historyDays') or 0) < 5 for code in codes)}
        def usable_minutes(code):
            minute = intraday.get(code) or {}
            try:
                at = datetime.fromisoformat(minute.get('asOf') or '')
                fresh = at.tzinfo is not None and 0 <= (self.clock()-at).total_seconds() < 300
            except (TypeError, ValueError):
                return False
            metrics = minute.get('metrics') or {}
            return fresh and any(metrics.get(key) is not None for key in
                ('speed_3m_pct', 'speed_5m_pct', 'local_high_5m', 'local_low_5m', 'vwap'))
        usable = sum(usable_minutes(code) for code in codes)
        quality['minute_coverage'] = {'requested': len(codes), 'usable': usable, 'missing': len(codes)-usable}
        def aligned_factor(code, packet):
            try:
                at = datetime.fromisoformat(packet.get('asOf') or '')
                return (at.tzinfo is not None and 0 <= (self.clock()-at).total_seconds() < 300
                        and at == datetime.fromisoformat((intraday.get(code) or {}).get('asOf') or ''))
            except (TypeError, ValueError):
                return False
        # Report the factors that survived the refreshed minute window, rather
        # than raw successes collected before a slow provider delayed the scan.
        quality['independent_evidence'].update(
            sector_confirmed=sum(bool((sectors.get(code) or {}).get('confirmed'))
                                 and aligned_factor(code, sectors[code]) for code in codes),
            fund_source_available=sum(bool((funds.get(code) or {}).get('metrics'))
                                      and aligned_factor(code, funds[code]) for code in codes))
        # Source availability and a bullish signal are different facts. A
        # computed negative sector/fund value is valid data, never a missing one.
        quality['independent_evidence'].update(
            sector_source_available=sum((sectors.get(code) or {}).get('metrics', {}).get('sector_return_5m_pct') is not None
                                        and aligned_factor(code, sectors[code]) for code in codes),
            fund_3m_available=sum((funds.get(code) or {}).get('metrics', {}).get('main_net_flow_3m') is not None
                                  and aligned_factor(code, funds[code]) for code in codes))
        quality['stageTimingsMs'][stage_name] = round((monotonic()-stage_started)*1000)

        from .admission_diagnostics import build_admission_diagnostics
        run['admissionDiagnostics'] = build_admission_diagnostics(
            researched, run['candidates'], quality, morning=is_morning)
        from .primary_readiness import read_primary_readiness
        run.update(read_primary_readiness(self.yao.data_dir, self.clock(),
            candidates=researched, slot=slot, official=bool(run.get('official'))))
        quality['admission_diagnostics'] = run['admissionDiagnostics']
        if reviewable:
            run['message'] = run['admissionDiagnostics']['summary']
        if daily_queued:
            run['message'] += f'另有{len(run["dailyCandidates"])}只日线观察，未计入正式主榜。'
        if self.selection_mode == 'auto':
            quality['minute_coverage']['deferredToDailyObservation'] = len(daily_queued)
        quality['deep_research_count'] = len(all_queued)
        quality['minute_research_count'] = len(researched)
        quote_stamps = sorted(q.get('provider_timestamp') or q.get('source_time') for q in quotes.values()
                              if q.get('provider_timestamp') or q.get('source_time'))
        quality['quote_coverage'] = {'requested': len(all_codes),
            'fresh': sum(not quote_check(quotes.get(code) or {}, code, self.clock()) for code in all_codes),
            'missing': sum(bool(quote_check(quotes.get(code) or {}, code, self.clock())) for code in all_codes),
            'source_time_min': quote_stamps[0] if quote_stamps else None,
            'source_time_max': quote_stamps[-1] if quote_stamps else None,
            'providers': sorted({q['source'] for q in quotes.values() if q.get('source')})}
        if self.opportunity_research:
            from .theme_opportunities import build_theme_opportunities
            prior_channels = next(((record.get('result') or {}).get('opportunityChannels')
                for record in history if (record.get('result') or {}).get('opportunityChannels')), {})
            completed = self.clock()
            # Readiness/diagnostic tail work can cross the delivery boundary
            # after finish_profiles. Recheck the original slot immediately
            # before the independent opportunity assessment; never backfill it.
            completed_clock = completed.time().replace(tzinfo=None)
            late = (completed-datetime.fromisoformat(target_at)).total_seconds() if target_at else None
            window_status = None
            if slot == '1455' and completed_clock >= time(14, 57):
                window_status = 'expired'
            elif run.get('official') and late is not None and late >= 120:
                window_status = 'missed_slot'
            if target_at:
                run['delivery']['late_seconds'] = max(0., late)
            if window_status:
                run.update(status=window_status, candidates=[], nextDayWatchlist=[],
                           nextDayContinuationWatchlist=[],
                           message='机会评估完成时已超过本轮发布窗口，仅保留遗漏记录，不补发推荐')
                run['profileCandidates'] = {key: [] for key in run.get('profileCandidates', {})}
                reviewable = False
            else:
                reviewable = run['status'] in {'completed_observations', 'no_candidates_with_coverage_limits'}
                # The legacy formal lane expires every candidate at 14:57.
                # Its rule does not own a manual funds research request, whose
                # quote/book/evidence checks still apply until the close.
                if (slot == 'live' and not run.get('official') and run['status'] == 'expired'
                        and time(14, 57) <= completed_clock < time(15)):
                    run['legacySelectionStatus'] = 'expired'
                    run['status'] = 'no_candidates_with_coverage_limits'
                    reviewable = True
            quality['opportunityPublication'] = {'checkedAt': completed.isoformat(),
                'scanSlot': slot, 'official': bool(run.get('official')), 'targetAt': target_at,
                'permitted': reviewable, 'windowStatus': window_status or run['status']}
            run['opportunityChannels'] = build_theme_opportunities(
                researched if reviewable else [], completed, top_n=top_n,
                theme_board=run.get('themeBoard'),
                minute_packets=opportunity_minutes, daily_packets=daily,
                contexts=prepared_context, previous=prior_channels, sector_flow_packets=sector_flows)
            run['opportunityRecommendationCount'] = len(run['opportunityChannels']['recommendations'])
            run['marketBrief'] = build_market_brief(market_context_packet, quotes, completed,
                opportunities=run['opportunityChannels'])
            quality['opportunityDiscovery'] = run['opportunityChannels']['diagnostics']
            # Freeze selected and unselected members at the same completed scan.
            # Stale/missing quotes remain gaps in the feedback ledger; no later
            # price is substituted for an unavailable decision-time reference.
            theme_members = {}
            for theme in run['themeBoard'].get('themes', []):
                if theme.get('selected'):
                    for code in theme.get('memberCodes', []):
                        theme_members.setdefault(str(code), []).append(theme['id'])
            selected = {row['code'] for row in run['opportunityChannels']['recommendations']}
            research_by_code = {row['code']: row for row in researched}
            frame_rows = {str(row['code']): row for row in clean(frame.to_dict('records'))}
            run['themeResearchUniverse'] = []
            for code, ids in theme_members.items():
                item = research_by_code.get(code, {})
                quote = quotes.get(code) or item.get('quote') or {}
                run['themeResearchUniverse'].append({'code': code, 'name': (frame_rows.get(code) or {}).get('name') or quote.get('name') or code,
                    'price': quote.get('price'), 'source': quote.get('source'),
                    'source_time': quote.get('provider_timestamp') or quote.get('source_time'),
                    'themeIds': ids, 'selected': code in selected, 'researched': code in research_by_code,
                    'eligibleUniverse': code in frame_rows})
            if reviewable:
                run['message'] = (f'重点观察{len(run["marketBrief"]["focusStocks"])}只，'
                    f'资金与买点条件满足{run["opportunityRecommendationCount"]}只；依据、待确认条件和风险逐股展示。')

    def _persist_run(self, run):
        """Finish research and ledger work inside the official slot claim."""
        from .signal_learning import SignalLearningService
        result = clean(run)
        if '_nextDayRanking' in result:
            from .next_day_watch import finalize_next_day_publication
            finalize_next_day_publication(result)
        result.update(modelVersion=SCORE_VERSION, model_version=SCORE_VERSION, llmUsed=False)
        slot = result.get('scanSlot')
        if slot == 'review' and result.get('status') == 'audit_only':
            from .minute_history import archive_universe
            learning = SignalLearningService(self.yao.data_dir)
            try:
                result['dailyObservationReview'] = learning.review_daily_observations(
                    self.clock(), max_labels=300, budget_seconds=4.0)
            except Exception as error:
                result['dailyObservationReview'] = {'status': 'failed', 'reason': type(error).__name__}
            # Preserve the independent daily checkpoint before new public I/O.
            self.db.save_yao_run(clean(result))
            from .daily_observation_queue import review_published_closes
            try:
                result['publishedCloseReview'] = review_published_closes(learning)
            except Exception as error:
                result['publishedCloseReview'] = {'status': 'failed', 'reason': type(error).__name__}
            from .theme_feedback import ThemeFeedbackStore
            feedback_store = ThemeFeedbackStore(self.yao.data_dir)
            try:
                pending = feedback_store.pending_codes(self.clock(), limit=2000)
                batches, _ = bounded_fetch_map(self._quotes,
                    [pending[start:start+20] for start in range(0, len(pending), 20)],
                    workers=4, timeout=20)
                close_quotes = {code: quote for batch in batches for code, quote in batch.items()}
                result['themeFeedback'] = feedback_store.review(self.clock(), close_quotes)
            except Exception as error:
                result['themeFeedback'] = {'status': 'unavailable', 'summary': '盘后快照核验暂不可用',
                    'gaps': [type(error).__name__]}
            try:
                recovered = feedback_store.retry_daily_closes(self.clock(), clock=self.clock)
                for report in recovered:
                    if report['sourceDay'] == self.clock().date().isoformat():
                        result['themeFeedback'] = report
                result['themeCloseRetries'] = [{'sourceDay': row['sourceDay'], 'checkedAt': row['asOf'],
                    'observedCount': row['observedCount'],
                    'watchObservedCount': row['marketBriefFeedback']['observedCount']} for row in recovered]
            except Exception as error:
                result['themeCloseRetryError'] = type(error).__name__
            self.db.save_yao_run(clean(result))
            # Settle existing evidence before potentially slow public I/O. Save
            # this checkpoint so interruption cannot hide work already done.
            result['learningReview'] = learning.review_due(self.clock())
            result['reviewProgress'] = {'stage': 'archived_evidence_reviewed', 'at': self.clock().isoformat()}
            self.db.save_yao_run(clean(result))
            try:
                requirements = learning.review_requirements(self.clock())
                result['priorityMinuteArchive'] = archive_universe(
                    requirements, self.clock(), self.yao.data_dir/'minute_history',
                    include_registered=False, timeout=120, count=1970, required_days=requirements)
                verified = self._verify_archived_quotes(list(requirements),self.clock(),timeout=30)
                verified.pop('lineages', None)
                result['priorityIndependentVerification'] = verified
                result['learningReview'] = learning.review_due(self.clock())
            except Exception as error:
                result['priorityMinuteArchive'] = {'status': 'failed', 'reason': type(error).__name__}
            result['reviewProgress'] = {'stage': 'signal_review_saved', 'at': self.clock().isoformat()}
            self.db.save_yao_run(clean(result))
            try:
                result['recordHistoryIndex'] = learning.backfill_record_history(limit=32)
            except Exception as error:
                result['recordHistoryIndex'] = {'status': 'failed', 'reason': type(error).__name__}
            try:
                result['observationReview'] = review_local_observations(
                    self.db, self.quote_fetcher, self.clock(), clock=self.clock)
            except Exception as error:
                result['observationReview'] = {'status': 'failed', 'reason': type(error).__name__}
            try:
                snapshot = self.yao._fetch_snapshot()
                received = self.clock()
                result['marketEmotionArchive'] = self._observe_market_emotion(mainboard(snapshot), received)
                universe = mainboard(snapshot)['code'].tolist()
                universe_gap = None
            except Exception:
                universe, universe_gap = [], '本轮股票目录刷新失败，继续采集已登记全量股票池'
            try:
                archived_codes = []
                result['minuteArchiveMaintenance'] = archive_universe(
                    universe, self.clock(), self.yao.data_dir/'minute_history', timeout=180)
                archived_codes = [item['code'] for item in result['minuteArchiveMaintenance'].get('details',[])
                                  if item.get('code')]
                verified = self._verify_archived_quotes(list(dict.fromkeys([*universe,*archived_codes])),
                                                        self.clock(),timeout=45)
                verified.pop('lineages', None)
                result['archiveIndependentVerification'] = verified
                # Today's close can now be independently verified. Settle it
                # within this same review instead of waiting for tomorrow.
                result['learningReview'] = learning.review_due(self.clock())
            except Exception as error:
                result['minuteArchiveMaintenance'] = {'status': 'failed', 'reason': type(error).__name__}
            if universe_gap:
                result['minuteArchiveMaintenance']['universeGap'] = universe_gap
            # Repair the fixed historical window outside the live quote budget.
            # Keep this bounded and resumable; past publication eligibility is immutable.
            from .history_preparation import read_preparation_status
            from .history_maintenance import run_history_preparation
            try:
                previous_pool = read_preparation_status(self.yao.data_dir/'minute_history').get('requestedCodes', [])
                result['historicalPreparation'] = run_history_preparation(
                    self.yao.data_dir, previous_pool or universe or archived_codes, self.clock(),
                    timeout=120, max_codes=40)
            except Exception as error:
                result['historicalPreparation'] = {'status': 'failed', 'reason': type(error).__name__}
            from .morning_task import morning_readiness
            result['reviewProgress'] = {'stage': 'history_prepared', 'at': self.clock().isoformat()}
            self.db.save_yao_run(clean(result))
            try:
                from .task_learning import TaskLearner
                result['primaryReadiness'] = TaskLearner(learning).refresh_readiness(self.clock())
            except Exception as error:
                result['primaryReadiness'] = {'status': 'progress_unknown', 'reason': type(error).__name__,
                    'message': 'T+1样本审计暂未完成；已保存本轮复盘，不把未知样本数记为零。'}
            try:
                result['morningReadiness'] = morning_readiness(learning, self.clock(), refresh=True)
            except Exception as error:
                result['morningReadiness'] = {'status': 'deferred', 'reason': type(error).__name__,
                    'message': '研究样本统计暂不可用，已保存本轮复盘。'}
            result['reviewProgress'] = {'stage': 'completed', 'at': self.clock().isoformat(),
                'meaning': '已处理可用证据；缺失样本仍待补齐，不等于模型已学习'}
        elif slot == 'weekly' and result.get('status') == 'audit_only':
            result['localTraining'] = SignalLearningService(self.yao.data_dir).train_and_evaluate(self.clock())
        elif slot in ('live','0920','0925','0940','0955','1030','1455'):
            if result.get('themeBoard'):
                from .theme_feedback import ThemeFeedbackStore
                try:
                    result['themeFeedbackArchive'] = ThemeFeedbackStore(self.yao.data_dir).save_scan(result, self.clock())
                except (OSError, ValueError, TypeError, sqlite3.Error) as error:
                    result['themeFeedbackArchive'] = {'status': 'unavailable', 'reason': type(error).__name__}
            learning = SignalLearningService(self.yao.data_dir)
            result = learning.persist_scan(
                result, slot, result.get('cutoff_at') or self.clock(), bool(result.get('official')))
            from .primary_readiness import read_primary_readiness
            if not (result.get('learningLedger') or {}).get('idempotentReplay'):
                result.update(read_primary_readiness(self.yao.data_dir, self.clock(),
                    candidates=[*result.get('controls', []), *result.get('candidates', [])],
                    slot=slot, official=bool(result.get('official')), ledger=result.get('learningLedger')))
            try:
                result['dailyObservationReview'] = learning.review_daily_observations(
                    self.clock(), max_labels=120, budget_seconds=1.0)
            except Exception as error:
                result['dailyObservationReview'] = {'status': 'failed', 'reason': type(error).__name__}
        from .potential_picks import prepare_reference_assessment
        prepare_reference_assessment(result)
        context = getattr(self, '_strategy_context', None)
        if result.get('auctionAssessment'):
            from .opening_auction import auction_publication
            result['strategySelection'] = auction_publication(result)
        elif context and result.get('status') in {'expired', 'completed_observations', 'no_candidates_with_coverage_limits'}:
            from .strategy_channels import build_strategy_publication
            # Build once from this scan and the rules captured at submission.
            # Frozen historical publications never run through this path.
            result['strategySelection'] = build_strategy_publication(
                result, strategy_id=context['id'], custom_rules=context['rules'], top_n=5)
            if result['strategySelection']['items'] and not result.get('official') and result.get('scanSlot') == 'live':
                result.setdefault('legacySelectionStatus', result['status'])
                result['status'] = 'completed_observations'
        from src.services.stock_king_display import LocalPicksDisplayStore, displayable_run, publish_picks
        if result.get('run_id') and displayable_run(result):
            def freeze_scan(publication):
                result['publishedPicks'] = publication
                result['publishedPickCount'] = len(publication['items']) if publication['status'] == 'published' else None
                if publication.get('strategyId'):
                    result['strategySelection'] = {key: publication[key] for key in ('version', 'items',
                        'strategyId', 'strategyName', 'strategyVersion', 'channels', 'ruleSnapshots', 'selectionPolicy', 'heatWatch')
                        if key in publication}
                    result['strategySelection'].update(sourceRunId=publication['runId'], sourceTime=publication['asOf'])
                self.db.save_yao_run(clean(result))
            publish_picks(self.yao.data_dir, result, persist=freeze_scan)
            if (result.get('publishedPicks') or {}).get('status') == 'published':
                LocalPicksDisplayStore(self.db, data_dir=self.yao.data_dir).save(
                    result, source='scheduled' if result.get('official') else 'manual')
        else:
            self.db.save_yao_run(clean(result))
        if (slot in ('live', '0940', '0955', '1030', '1455')
                and not (result.get('premarketAssessment') or result.get('auctionAssessment'))
                and result.get('status') in ('completed_observations', 'no_candidates_with_coverage_limits')):
            from .history_maintenance import start_history_preparation
            codes = list(dict.fromkeys([*result.get('historyPreparationCodes', []),
                *(row['code'] for key in ('controls', 'candidates')
                  for row in result.get(key, []) if row.get('code'))]))
            try:
                start_history_preparation(self.yao.data_dir, codes)
            except Exception:
                import logging
                logging.getLogger(__name__).exception('Unable to start history preparation; saved scan retained')
        return clean(result)
