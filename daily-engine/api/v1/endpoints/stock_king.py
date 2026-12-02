"""Private Stock King desktop integration endpoints."""
from __future__ import annotations

import uuid
import threading
from copy import deepcopy
import hashlib
import json
from typing import Any, Dict, Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse, ORJSONResponse
from pydantic import BaseModel, Field

try:
    import orjson as _orjson
except ImportError:
    _orjson = None

from api.deps import get_config_dep, get_database_manager
from api.v1.errors import api_error
from src.config import Config
from src.services.task_queue import TaskStatus as QueueTaskStatus
from src.services.task_queue import get_task_queue
from src.services.stock_king_service import StockKingService, STOCK_KING_SCHEMA_VERSION
from src.services.yao_scout import AdaptiveKingService, YaoScoutService
from src.storage import DatabaseManager
from src.services.yao_scout.local_opportunities import LocalOpportunityService
from src.services.stock_king_display import LocalPicksDisplayStore
from src.services.stock_king_publications import published_count

router = APIRouter()
_refresh_lock = threading.RLock()
_refresh_tasks: dict[str, str] = {}
_refresh_strategies: dict[str, Dict[str, Any]] = {}


def _picks_json_response(payload: Dict[str, Any]) -> JSONResponse:
    # The packaged engine includes orjson; source/dev environments may not.
    # Both render immediately; the display route calls this inside its worker.
    return ORJSONResponse(payload) if _orjson is not None else JSONResponse(payload)


class PicksRequest(BaseModel):
    max_per_board: int = Field(5, ge=5, le=50)
    force: bool = False
    scan_slot: Literal["auto", "live", "0920", "0922", "0925", "0940", "0955", "1030", "1455"] = "live"
    top_n: int = Field(5, ge=0, le=5)
    official: bool | None = None
    allow_missed: bool = False
    strategy_id: str = Field('all', min_length=1, max_length=80, pattern=r'^[a-zA-Z0-9_.-]+$')


class AdaptiveRunRequest(BaseModel):
    scan_slot: Literal["0920", "0922", "0925", "0940", "0955", "1030", "1455", "review", "weekly"]
    top_n: int = Field(5, ge=0, le=5)
    allow_missed: bool = False


class AdviceRequest(BaseModel):
    symbol_code: str = Field(..., min_length=1, max_length=32)
    research_note: Dict[str, str] = Field(default_factory=dict)
    technical_snapshot: Dict[str, Any] = Field(default_factory=dict)


def _refresh_task_payload(task) -> Dict[str, Any]:
    def timestamp(value):
        return value.astimezone().isoformat() if value is not None else None
    completed = task.status == QueueTaskStatus.COMPLETED
    # Status requests must never walk or serialize research evidence. Older
    # in-memory tasks may still hold a full saved display; read only its identity.
    result = task.result if completed and isinstance(task.result, dict) else {}
    adaptive = result.get("adaptive")
    adaptive = adaptive if isinstance(adaptive, dict) else {}
    return {
        "task_id": task.task_id,
        "trace_id": task.trace_id or task.task_id,
        "status": task.status.value if isinstance(task.status, QueueTaskStatus) else str(task.status),
        "progress": task.progress,
        "message": task.message,
        "error": task.error,
        "created_at": timestamp(task.created_at),
        "started_at": timestamp(task.started_at),
        "completed_at": timestamp(task.completed_at),
        "result": None,
        "resultPersisted": completed and bool(result),
        "displayRunId": result.get("displayRunId") or adaptive.get("run_id") or adaptive.get("runId"),
        "displayGeneratedAt": result.get("displayGeneratedAt") or result.get("generatedAt") or adaptive.get("generatedAt"),
        **{key: result[key] for key in ('scanRunId', 'publishedRunId', 'publicationStatus') if key in result},
        **_refresh_strategies.get(task.task_id, {}),
    }


def _active_refresh(queue, storage_key):
    task_id = _refresh_tasks.get(storage_key)
    task = queue.get_task(task_id) if task_id else None
    return task if task and task.status in (QueueTaskStatus.PENDING, QueueTaskStatus.PROCESSING) else None


def _strategy_store(display_store):
    from src.services.yao_scout.strategy_channels import StrategyRuleStore
    return StrategyRuleStore(display_store.path.parent / 'strategy-rules-v1.sqlite3')


def _strategy_identity(catalog, strategy_id):
    from src.services.yao_scout.strategy_channels import VERSION
    selected = next((row for row in catalog if row['id'] == strategy_id), None)
    if strategy_id == 'all':
        selected = {'id': 'all', 'name': '全部打法', 'version': VERSION}
    if selected is None or (strategy_id != 'all' and not selected.get('enabled')):
        raise api_error(422, 'stock_king_strategy_unavailable', '所选打法不存在或尚未启用，请重新选择')
    relevant = [{key: row[key] for key in ('id', 'name', 'version', 'baseStrategy', 'conditions', 'rankBy', 'description', 'enabled')
                 if key in row} for row in ([row for row in catalog if row.get('enabled')] if strategy_id == 'all' else [selected])]
    fingerprint = hashlib.sha256(json.dumps(relevant, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return {'strategyId': selected['id'], 'strategyName': selected['name'],
            'strategyVersion': selected['version'], 'strategyFingerprint': fingerprint}


def _capture_strategy(display_store, strategy_id):
    from src.services.yao_scout.strategy_channels import catalog_rules
    rules = _strategy_store(display_store).list()
    return deepcopy(rules), _strategy_identity(catalog_rules(rules), strategy_id)


@router.get('/picks/strategies')
def get_picks_strategies(db_manager: DatabaseManager = Depends(get_database_manager)):
    from src.services.yao_scout.strategy_channels import catalog_rules, FIELDS
    catalog = catalog_rules(_strategy_store(LocalPicksDisplayStore(db_manager)).list())
    fingerprints = {key: _strategy_identity(catalog, key)['strategyFingerprint']
                    for key in ['all', *[row['id'] for row in catalog if row.get('enabled')]]}
    return {'items': [{**row, 'strategyFingerprint': fingerprints.get(row['id'])} for row in catalog],
            'availableFields': FIELDS, 'defaultStrategyId': 'all',
            'defaultStrategyFingerprint': fingerprints['all'], 'strategyFingerprints': fingerprints}


@router.post('/picks/strategies/import')
def import_picks_strategy(document: Dict[str, Any], db_manager: DatabaseManager = Depends(get_database_manager)):
    try:
        return {'strategy': _strategy_store(LocalPicksDisplayStore(db_manager)).import_rule(document)}
    except ValueError as error:
        raise api_error(422, 'stock_king_strategy_invalid', str(error)) from error


class StrategyPreviewRequest(BaseModel):
    strategy_id: str = Field(..., min_length=1, max_length=80)
    run_id: str = Field('', max_length=150)


@router.post('/picks/strategies/preview')
def preview_picks_strategy(request: StrategyPreviewRequest,
                           db_manager: DatabaseManager = Depends(get_database_manager)):
    store = LocalPicksDisplayStore(db_manager)
    latest = store.publications.latest() if not request.run_id else None
    run_id = request.run_id or (latest or {}).get('runId')
    row = db_manager.get_yao_run(run_id) if run_id else None
    run = (row or {}).get('result')
    if not isinstance(run, dict):
        raise api_error(404, 'stock_king_preview_source_missing', '暂无可试跑的完整扫描，请先完成一次扫描')
    try:
        result = _strategy_store(store).preview(run, request.strategy_id)
        return {**result, 'runId': run_id, 'status': 'previewed'}
    except ValueError as error:
        raise api_error(422, 'stock_king_strategy_preview_invalid', str(error)) from error


class StrategyEnableRequest(BaseModel):
    confirm: bool = False
    enabled: bool = True
    expected_version: str | None = Field(None, max_length=32)
    expected_fingerprint: str | None = Field(None, max_length=128)


@router.post('/picks/strategies/{strategy_id}/enable')
def enable_picks_strategy(strategy_id: str, request: StrategyEnableRequest,
                         db_manager: DatabaseManager = Depends(get_database_manager)):
    if request.confirm is not True:
        raise api_error(422, 'stock_king_strategy_confirmation_required', '请先查看试跑结果并确认启用')
    try:
        expected = {key: value for key, value in (
            ('expected_version', request.expected_version), ('expected_fingerprint', request.expected_fingerprint)) if value is not None}
        return {'strategy': _strategy_store(LocalPicksDisplayStore(db_manager)).set_enabled(strategy_id, request.enabled, **expected)}
    except ValueError as error:
        raise api_error(422, 'stock_king_strategy_enable_invalid', str(error)) from error


@router.post("/picks/refresh", status_code=202)
def refresh_local_picks(
    request: PicksRequest,
    config: Config = Depends(get_config_dep),
    db_manager: DatabaseManager = Depends(get_database_manager),
) -> Dict[str, Any]:
    store = LocalPicksDisplayStore(db_manager)
    rules, strategy = _capture_strategy(store, request.strategy_id)
    queue = get_task_queue()
    with _refresh_lock:
        active = _active_refresh(queue, store.storage_key)
        if active:
            active_strategy = _refresh_strategies.get(active.task_id, {'strategyId': 'all', 'strategyVersion': 'all'})
            if (active_strategy.get('strategyId'), active_strategy.get('strategyFingerprint')) != (strategy['strategyId'], strategy['strategyFingerprint']):
                raise api_error(409, 'stock_king_other_strategy_running', '另一打法正在扫描，请等待完成后再提交所选打法')
            return _refresh_task_payload(active)
        task_id = uuid.uuid4().hex

        def execute() -> Dict[str, Any]:
            def report(progress, message):
                queue.update_task_progress(task_id, progress, message)
            report(10, "正在读取历史记录，准备本地精选刷新")
            result = LocalOpportunityService(
                YaoScoutService(config=config, db_manager=db_manager), progress_callback=report,
            ).run("live", top_n=request.top_n, official=False,
                  strategy_id=strategy['strategyId'], strategy_rules=rules)
            report(98, "扫描完成，正在保存本次展示结果")
            saved = store.save(result)
            # Persistence is the completion boundary. The task queue retains
            # only this receipt; the display endpoint serves the saved view.
            return {
                "resultPersisted": True,
                "displayRunId": saved.get("displayRunId"),
                "displayGeneratedAt": saved.get("generatedAt"),
                **({'scanRunId': result.get('run_id'),
                    'publishedRunId': result['publishedPicks'].get('runId') if result['publishedPicks'].get('status') == 'published' else None,
                    'publicationStatus': result['publishedPicks'].get('status')}
                   if isinstance(result.get('publishedPicks'), dict) else {}),
            }

        task = queue.submit_background_task(
            execute, stock_code="king_local_refresh", stock_name="本地精选刷新",
            report_type="stock_king_local_refresh", message="本地精选刷新已加入队列",
            task_id=task_id, trace_id=task_id,
        )
        _refresh_tasks[store.storage_key] = task_id
        _refresh_strategies[task_id] = strategy
        return _refresh_task_payload(task)


@router.get("/picks/refresh/tasks/{task_id}")
async def get_local_picks_refresh_task(task_id: str) -> JSONResponse:
    task = get_task_queue().get_task(task_id)
    if task is None or task.report_type != "stock_king_local_refresh":
        raise api_error(404, "stock_king_refresh_task_not_found", "本地精选刷新任务不存在或已过期，上次展示结果仍保留")
    return _picks_json_response(_refresh_task_payload(task))


@router.get("/picks/display")
def get_local_picks_display(
    strategy_id: str = '',
    db_manager: DatabaseManager = Depends(get_database_manager),
) -> JSONResponse:
    store = LocalPicksDisplayStore(db_manager)
    if strategy_id:
        latest = store.publications.latest(strategy_id)
        snapshot = store.history_snapshot(latest['runId']) if latest else None
        payload = ({'adaptive': snapshot['result'], 'displayRunId': snapshot['run_id'],
                    'generatedAt': snapshot['result'].get('generatedAt'), 'displaySnapshotVersion': 1,
                    'schemaVersion': STOCK_KING_SCHEMA_VERSION, 'displaySource': 'strategy_history',
                    'candidateCount': snapshot['publishedPickCount'], 'savedRecommendationCount': snapshot['publishedPickCount'],
                    'publishedPickCount': snapshot['publishedPickCount']} if snapshot else {})
    else:
        payload = store.read()
    payload = store.with_current_primary_readiness(payload)
    with _refresh_lock:
        active = _active_refresh(get_task_queue(), store.storage_key)
        if active:
            payload["refreshTask"] = _refresh_task_payload(active)
    # This synchronous route runs in FastAPI's worker pool. Render here rather
    # than letting FastAPI recursively encode the payload on the event loop.
    return _picks_json_response(payload)


@router.post("/picks")
def get_picks(
    request: PicksRequest,
    config: Config = Depends(get_config_dep),
    db_manager: DatabaseManager = Depends(get_database_manager),
) -> Dict[str, Any]:
    payload = StockKingService(config, db_manager).picks(
        max_per_board=request.max_per_board,
        force=request.force,
        scan_slot=request.scan_slot,
        top_n=request.top_n,
        official=request.official,
        allow_missed=request.allow_missed,
        strategy_id=request.strategy_id,
    )
    payload['publishedPickCount'] = published_count((payload.get('adaptive') or {}).get('publishedPicks'))
    return payload


@router.post("/picks/runs", status_code=202)
def start_adaptive_run(
    request: AdaptiveRunRequest,
    config: Config = Depends(get_config_dep),
    db_manager: DatabaseManager = Depends(get_database_manager),
) -> Dict[str, Any]:
    task_id = uuid.uuid4().hex
    queue = get_task_queue()

    def execute() -> Dict[str, Any]:
        queue.update_task_progress(task_id, 10, "正在读取历史先验与校准状态")
        result = LocalOpportunityService(YaoScoutService(config=config, db_manager=db_manager)).run(
            request.scan_slot,
            top_n=request.top_n,
            official=True,
            allow_missed=request.allow_missed,
        )
        queue.update_task_progress(task_id, 98, "本地信号、对照样本及复盘状态已保存")
        return result

    task = queue.submit_background_task(
        execute,
        stock_code="king_adaptive",
        stock_name=f"King精选 / {request.scan_slot}",
        report_type="stock_king_adaptive",
        message="自适应King精选任务已提交",
        task_id=task_id,
        trace_id=task_id,
    )
    return {
        "task_id": task.task_id,
        "trace_id": task.trace_id or task.task_id,
        "status": task.status.value if isinstance(task.status, QueueTaskStatus) else str(task.status),
        "message": task.message or "自适应King精选任务已提交",
    }


@router.get("/picks/tasks/{task_id}")
def get_adaptive_task(task_id: str) -> Dict[str, Any]:
    task = get_task_queue().get_task(task_id)
    if task is None or task.report_type != "stock_king_adaptive":
        raise api_error(404, "stock_king_task_not_found", f"King精选任务 {task_id} 不存在或已过期")
    return {
        "task_id": task.task_id,
        "trace_id": task.trace_id or task.task_id,
        "status": task.status.value if isinstance(task.status, QueueTaskStatus) else str(task.status),
        "progress": task.progress,
        "message": task.message,
        "error": task.error,
        "result": task.result if task.status == QueueTaskStatus.COMPLETED and isinstance(task.result, dict) else None,
    }


@router.get("/picks/latest")
def get_latest_adaptive_run(
    scan_slot: Literal["live", "0920", "0922", "0925", "0940", "0955", "1030", "1455", "review", "weekly"] = "live",
    db_manager: DatabaseManager = Depends(get_database_manager),
) -> Dict[str, Any]:
    row = db_manager.get_latest_yao_run(mode=f"king_{scan_slot}")
    if not row:
        raise api_error(404, "stock_king_run_not_found", f"尚无 {scan_slot} King精选运行")
    return row


@router.get("/picks/history")
def get_adaptive_history(
    limit: int = Query(20, ge=1, le=100),
    scan_slot: str | None = Query(None, pattern="^(live|0920|0922|0925|0940|0955|1030|1455|review|weekly)$"),
    db_manager: DatabaseManager = Depends(get_database_manager),
) -> Dict[str, Any]:
    mode = f"king_{scan_slot}" if scan_slot else None
    rows = db_manager.list_yao_runs(
        limit=100 if mode is None else limit,
        mode=mode,
        include_result=True,
    )
    if mode is None:
        rows = [row for row in rows if str(row.get("mode") or "").startswith("king_")][:limit]
    store = LocalPicksDisplayStore(db_manager)
    for row in rows:
        run = row.get('result')
        if isinstance(run, dict) and row.get('mode') not in {'king_review', 'king_weekly'}:
            publication = store.publication(run)
            row['result'] = {**run, 'publishedPicks': publication}
            row['publishedPickCount'] = published_count(publication)
    return {"items": rows, "count": len(rows)}


@router.get("/picks/history/{run_id}")
def get_adaptive_snapshot(run_id: str, db_manager: DatabaseManager = Depends(get_database_manager)) -> JSONResponse:
    row = LocalPicksDisplayStore(db_manager).history_snapshot(run_id)
    if not row:
        raise api_error(404, "stock_king_run_not_found", "未找到该轮精选快照")
    return _picks_json_response(row)


@router.get("/picks/learning")
def get_adaptive_learning(
    config: Config = Depends(get_config_dep),
    db_manager: DatabaseManager = Depends(get_database_manager),
) -> Dict[str, Any]:
    return _signal_learning(config, db_manager).learning_state()


def _signal_learning(config, db_manager):
    from src.services.yao_scout.signal_learning import SignalLearningService
    return SignalLearningService(YaoScoutService(config=config, db_manager=db_manager).data_dir)


@router.get('/picks/records')
def get_published_records(date: str = '', symbol: str = '', version: str = '', run_id: str = '',
                          scope: Literal['current', 'history'] = 'current', compact: bool = False,
                          db_manager: DatabaseManager = Depends(get_database_manager)):
    store = LocalPicksDisplayStore(db_manager)
    records = store.records(
        run_id=run_id, date=date, symbol=symbol, version=version, scope=scope)
    if scope == 'history' and not run_id and any(doc.get('ruleSnapshots') for doc in records['items']):
        from src.services.yao_scout.strategy_outcomes import summarize_strategy_outcomes
        records['strategyOutcomes'] = summarize_strategy_outcomes(records['items'], store.path.parent)
    return _picks_json_response(records) if compact else records


@router.get('/picks/research-records')
def get_signal_records(date: str = '', symbol: str = '', version: str = '',
    compact: bool = False, include_controls: bool = True, run_id: str = '',
    config: Config = Depends(get_config_dep), db_manager: DatabaseManager = Depends(get_database_manager)):
    from src.services.yao_scout.theme_feedback import ThemeFeedbackStore
    service = _signal_learning(config, db_manager)
    records = service.history({'date': date, 'symbol': symbol, 'version': version,
                               'compact': compact, 'include_controls': include_controls, 'run_id': run_id})
    if any(s.get('marketBriefFocus') for run in records.get('items', []) for s in run.get('signals', [])):
        ThemeFeedbackStore(service.data_dir).record_close_reviews(records, service.clock())
    return _picks_json_response(records) if compact else records


@router.get('/picks/reviews')
def get_signal_reviews(date: str = '', symbol: str = '', version: str = '', compact: bool = False,
    limit: int | None = Query(default=None, ge=1, le=5000),
    config: Config = Depends(get_config_dep), db_manager: DatabaseManager = Depends(get_database_manager)):
    return _picks_json_response(_signal_learning(config, db_manager).reviews({
        'date': date, 'symbol': symbol, 'version': version, 'compact': compact,
        'limit': limit or (120 if compact else 1000)}))


@router.post("/advice")
def get_advice(request: AdviceRequest, config: Config = Depends(get_config_dep)) -> Dict[str, Any]:
    return StockKingService(config).advice(
        request.symbol_code,
        research_note=request.research_note,
        technical_snapshot=request.technical_snapshot,
    )


class EconomyReviewRequest(BaseModel):
    request_id: str
    ai_config: Dict[str, Any] = Field(repr=False)
    codes: list[str] = Field(min_length=1,max_length=5)
    evidence: Dict[str, Any]
    prompt: str = Field(min_length=1,max_length=32768)


def economy_service(db_manager):
    from src.services.economy_review import EconomyReviewService
    from sqlalchemy.engine import make_url
    return EconomyReviewService(make_url(db_manager._db_url).database)


@router.post('/ai/reviews')
def economy_review(request: EconomyReviewRequest, db_manager: DatabaseManager = Depends(get_database_manager)):
    try:
        return economy_service(db_manager).run(request.request_id, request.ai_config, request.codes, request.evidence, request.prompt)
    except ValueError as exc:
        raise api_error(400, 'economy_review_failed', str(exc)) from None


@router.get('/ai/reviews/{request_id}')
def economy_review_status(request_id: str, db_manager: DatabaseManager = Depends(get_database_manager)):
    try:
        return economy_service(db_manager).status(request_id)
    except ValueError as exc:
        raise api_error(404,'review_not_found',str(exc)) from None


@router.post('/ai/reviews/{request_id}/cancel')
def cancel_economy_review(request_id: str, db_manager: DatabaseManager = Depends(get_database_manager)):
    try:
        return economy_service(db_manager).cancel(request_id)
    except ValueError as exc:
        raise api_error(404,'review_not_found',str(exc)) from None


@router.get('/ai/budget')
def economy_budget(db_manager: DatabaseManager = Depends(get_database_manager)):
    return economy_service(db_manager).usage()


@router.post('/ai/budget')
def save_economy_budget(value: Dict[str, Any], db_manager: DatabaseManager = Depends(get_database_manager)):
    try:
        return economy_service(db_manager).settings(value)
    except ValueError as exc:
        raise api_error(400,'invalid_budget',str(exc)) from None
