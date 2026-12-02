"""Archived, point-in-time AKShare context shared by desktop and pip clients.

Publication dates are not report periods. Date-only publications become usable
the following day. Latest/revised vendor tables are never backfilled into a
historical decision: an archive must already have existed at that time.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta
import hashlib
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd

from .eastmoney_context import TABLES as EASTMONEY_TABLES, fetch_eastmoney_context

TZ = ZoneInfo("Asia/Shanghai")
VERSION = "akshare-context-v1"
FIELDS = {
    "financials": ["股票代码", "最新公告日期", "每股收益", "净利润-净利润", "净利润-同比增长",
                   "营业总收入-同比增长", "净资产收益率", "每股经营现金流量", "所处行业"],
    "forecast": ["股票代码", "公告日期", "预测指标", "预告类型", "业绩变动幅度"],
    "unlock": ["股票代码", "解禁时间", "解禁数量", "占解禁前流通市值比例"],
    "disclosures": ["股票代码", "公告日期", "公告标题", "公告标识", "公告链接"],
}
ENDPOINTS = {"financials": "stock_yjbb_em", "forecast": "stock_yjyg_em",
             "unlock": "stock_restricted_release_detail_em", "disclosures": "stock_notice_report"}

DISCLOSURE_URL = 'https://np-anotice-stock.eastmoney.com/api/security/ann'


def _announced_schedule(title):
    """A full date tied grammatically to the announced event, never the notice date."""
    if re.search(r'取消|延期|暂缓|更正|变更|拟于|预计|计划于', title):
        return None
    match = re.search(r'(?:将于|定于)(20\d{2})年(\d{1,2})月(\d{1,2})日'
                      r'(?:线上|在线|公开|正式)?(?:召开|举行|举办|发布)'
                      r'([^。；，]{0,24}(?:业绩说明会|产品发布会|投资者交流会|股东大会|股东会|新产品))', title)
    if not match:
        return None
    try:
        return date(*map(int, match.groups()[:3])).isoformat()
    except ValueError:
        return None


def fetch_recent_disclosures(endpoint, params, timeout, *, getter=None):
    """One bounded page of the same public announcement API used by desktop.

    This is explicitly partial discovery coverage, never a complete risk scan.
    Only vendor security associations and original titles are retained; no
    title is asserted to be a positive earnings surprise or complete document.
    """
    from .eastmoney_context import _get, HEADERS
    response = (getter or _get)(DISCLOSURE_URL, params={'page_size': '100', 'page_index': '1',
        'ann_type': 'SHA,CYB,SZA,BJA,INV', 'client_source': 'web', 'f_node': '0', 'stock_list': ''},
        headers=HEADERS, timeout=min(float(timeout), 6))
    response.raise_for_status()
    payload = response.json()
    listing = (payload.get('data') or {}).get('list')
    if not isinstance(listing, list) or len(listing) > 100:
        raise ValueError('disclosure_list_schema_changed')
    rows, seen = [], set()
    for item in listing:
        if not isinstance(item, dict) or not all(item.get(k) for k in ('art_code', 'title', 'notice_date')):
            raise ValueError('disclosure_record_schema_changed')
        securities = item.get('codes')
        if not isinstance(securities, list):
            raise ValueError('disclosure_security_schema_changed')
        article = str(item['art_code'])
        if not re.fullmatch(r'[A-Za-z0-9_-]+', article):
            raise ValueError('disclosure_identity_invalid')
        for security in securities:
            code = code_of(security.get('stock_code')) if isinstance(security, dict) else ''
            if not code or (code, article) in seen:
                continue
            seen.add((code, article))
            rows.append({'股票代码': code, '公告日期': str(item['notice_date'])[:10],
                         '公告标题': str(item['title']), '公告标识': article,
                         '公告链接': f'https://data.eastmoney.com/notices/detail/{code}/{article}.html'})
    frame = pd.DataFrame(rows, columns=FIELDS['disclosures'])
    frame.attrs.update(source='Eastmoney public company announcements', sourceUrl=DISCLOSURE_URL,
        pages=1, recordCount=len(rows), complete=False,
        collectionMethod='bounded_latest_100_announcements_not_full_coverage')
    return frame


def timestamp(value):
    result = datetime.fromisoformat(str(value)) if not isinstance(value, datetime) else value
    if result.tzinfo is None:
        raise ValueError("Timezone-aware decision/observation time required")
    return result.astimezone(TZ)


def number(value):
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def code_of(value):
    text = str(value).strip().removesuffix(".0")
    return text.zfill(6) if re.fullmatch(r"\d{1,6}", text) else ""


def quarter_ends(day, count=2):
    ends = [date(year, month, last) for year in range(day.year - 2, day.year + 1)
            for month, last in ((3, 31), (6, 30), (9, 30), (12, 31))]
    return sorted((d for d in ends if d < day), reverse=True)[:count]


def _event_identity(kind, params, row):
    """Content revisions have their own identity; identical downloads do not."""
    content = {key: row.get(key) for key in FIELDS[kind]}
    encoded = json.dumps([kind, params.get('date'), content], ensure_ascii=False,
                         sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def _first_seen_rows(folder, kind, params, rows, observed):
    first = {}
    for path in folder.glob('*.json'):
        try:
            old = json.loads(path.read_text(encoding='utf-8'))
            at = timestamp(old['observedAt'])
            if old.get('kind') != kind or old.get('status') != 'available' or at > observed:
                continue
            for row in old.get('rows', []):
                identity = _event_identity(kind, old.get('params') or {}, row)
                known = timestamp(row.get('_firstSeenAt') or old['observedAt'])
                if known <= at:
                    first[identity] = min(first.get(identity, known), known)
        except (OSError, ValueError, TypeError, KeyError):
            continue
    for row in rows:
        identity = _event_identity(kind, params, row)
        row['_eventId'] = identity
        row['_firstSeenAt'] = first.get(identity, observed).isoformat()
    return rows


def publication_time(value):
    """No invented intraday announcement time: use next midnight."""
    try:
        day = date.fromisoformat(str(value)[:10])
        return datetime.combine(day + timedelta(days=1), time(), TZ)
    except (ValueError, TypeError):
        return None


def fetch_akshare(endpoint, params, timeout):
    multiprocessing.freeze_support()
    ctx = multiprocessing.get_context('spawn')
    parent, child = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_fetch_worker, args=(child, endpoint, params), daemon=True)
    try:
        process.start()
        child.close()
        if not parent.poll(timeout):
            raise TimeoutError(endpoint + ' timed out')
        ok, result = parent.recv()
        if not ok:
            raise RuntimeError(result)
        return result
    finally:
        child.close()
        parent.close()
        if process.pid:
            process.join(.2)
            if process.is_alive():
                process.terminate()
                process.join(1)
            if process.is_alive():
                process.kill()
                process.join(1)
            process.close()


def _fetch_worker(connection, endpoint, params):
    try:
        import akshare as ak
        connection.send((True, getattr(ak, endpoint)(**params)))
    except Exception as exc:
        connection.send((False, type(exc).__name__ + ': ' + str(exc)[:120]))
    finally:
        connection.close()


class AkshareContextProvider:
    def __init__(self, directory, *, fetcher=None, clock=None, timeout=35):
        self.directory = Path(directory)
        self.fetcher = fetcher or fetch_eastmoney_context
        self.clock = clock or (lambda: datetime.now(TZ))
        self.timeout = timeout

    def _table(self, kind, params, cutoff, refresh):
        direct_table = EASTMONEY_TABLES.get(ENDPOINTS[kind]) if self.fetcher is fetch_eastmoney_context else None
        source = ('Eastmoney datacenter/' + direct_table['report']) if direct_table else 'AKShare/' + ENDPOINTS[kind]
        if kind == 'disclosures' and self.fetcher is fetch_eastmoney_context:
            source = 'Eastmoney public company announcements'
        source_url = direct_table['url'] if direct_table else DISCLOSURE_URL if kind == 'disclosures' else None
        key = hashlib.sha256(json.dumps([kind, params], sort_keys=True).encode()).hexdigest()[:20]
        folder = self.directory / key
        for path in sorted(folder.glob("*.json"), reverse=True):
            try:
                packet = json.loads(path.read_text(encoding="utf-8"))
                age = (cutoff - timestamp(packet["observedAt"])).total_seconds()
                if 0 <= age <= (900 if kind == 'disclosures' else 21600) and packet.get("version") == VERSION:
                    if any(not row.get('_firstSeenAt') for row in packet.get('rows', [])):
                        packet['rows'] = _first_seen_rows(folder, kind, params, packet['rows'],
                                                         timestamp(packet['observedAt']))
                    return packet
            except (OSError, ValueError, KeyError, TypeError):
                continue
        if not refresh:
            return {"kind": kind, "status": "unavailable", "rows": [], "params": params,
                    "source": source, "sourceUrl": source_url, "reason": "截止时点前无有效归档；禁止用当前数据补历史"}
        try:
            fetcher = fetch_recent_disclosures if kind == 'disclosures' and self.fetcher is fetch_eastmoney_context else self.fetcher
            frame = fetcher(ENDPOINTS[kind], params, self.timeout)
            required = {"股票代码", "最新公告日期" if kind == "financials" else "公告日期" if kind in {"forecast", "disclosures"} else "解禁时间"}
            required.update({'financials': {'净利润-净利润', '每股收益', '每股经营现金流量'},
                             'forecast': {'预测指标', '预告类型'},
                             'unlock': {'占解禁前流通市值比例'},
                             'disclosures': {'公告标题', '公告标识', '公告链接'}}[kind])
            if not isinstance(frame, pd.DataFrame) or not required.issubset(frame.columns):
                raise ValueError("provider_schema_changed")
            # Explicit allowlist discards unlock post-event returns and other future fields.
            rows = json.loads(frame.reindex(columns=FIELDS[kind]).to_json(orient="records", date_format="iso", force_ascii=False))
            for row in rows:
                row["股票代码"] = code_of(row["股票代码"])
            observed = timestamp(self.clock())
            rows = _first_seen_rows(folder, kind, params, rows, observed)
            packet = {"version": VERSION, "kind": kind, "params": params, "status": "available",
                      "source": frame.attrs.get('source') or source,
                      "sourceUrl": frame.attrs.get('sourceUrl') or source_url,
                      "collection": {key: frame.attrs[key] for key in ('pages', 'recordCount', 'complete', 'collectionMethod', 'sourceUrl', 'universeFilter', 'pageVersions')
                                     if key in frame.attrs},
                      "observedAt": observed.isoformat(), "rows": rows}
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / (observed.strftime("%Y%m%dT%H%M%S%f") + ".json")
            temporary = path.with_suffix("." + uuid4().hex + ".tmp")
            try:
                temporary.write_text(json.dumps(packet, ensure_ascii=False, allow_nan=False), encoding="utf-8")
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
            return packet
        except Exception as exc:
            return {"kind": kind, "params": params, "status": "unavailable", "rows": [],
                    "source": source, "sourceUrl": source_url, "reason": type(exc).__name__ + ": " + str(exc)[:120]}

    def collect(self, cutoff=None, *, refresh=True):
        now = timestamp(self.clock())
        cutoff = timestamp(cutoff or now)
        if refresh and abs((now - cutoff).total_seconds()) > 60:
            raise ValueError("Historical decisions must use refresh=False and prior archives")
        periods = quarter_ends(cutoff.date())
        current_quarter = date(cutoff.year, ((cutoff.month - 1) // 3 + 1) * 3, 1)
        next_month = (current_quarter.replace(day=28) + timedelta(days=4)).replace(day=1)
        forecast_period = next_month - timedelta(days=1)
        jobs = [("financials", {"date": d.strftime("%Y%m%d")}) for d in periods]
        jobs += [("forecast", {"date": d.strftime("%Y%m%d")}) for d in (forecast_period, periods[0])]
        jobs += [("unlock", {"start_date": cutoff.strftime("%Y%m%d"),
                             "end_date": (cutoff + timedelta(days=14)).strftime("%Y%m%d")})]
        jobs += [('disclosures', {})]
        with ThreadPoolExecutor(max_workers=3) as pool:
            tables = list(pool.map(lambda job: self._table(*job, cutoff, refresh), jobs))
        return {"version": VERSION, "tables": tables, "requestedAt": cutoff.isoformat(),
                "completedAt": timestamp(self.clock()).isoformat()}


def for_stock(bundle, code, cutoff):
    cutoff = timestamp(cutoff)
    code = code_of(code)
    output = {"version": VERSION, "code": code, "financials": None, "forecasts": [], "unlocks": [], "disclosures": [],
              "coverage": {}, "gaps": [], "decisionAt": cutoff.isoformat()}
    finances = []
    covered = {kind: [] for kind in FIELDS}
    for table in bundle.get("tables", []):
        kind = table.get("kind")
        if kind not in FIELDS:
            continue
        try:
            observed = timestamp(table["observedAt"])
            usable = table.get("status") == "available" and 0 <= (cutoff - observed).total_seconds() <= (900 if kind == 'disclosures' else 21600)
        except (ValueError, TypeError, KeyError):
            usable = False
        covered[kind].append(usable)
        if not usable:
            output["gaps"].append(kind + " 数据未取得、过期或尚未可知")
            continue
        if kind == 'disclosures':
            output['disclosureCoverage'] = {'status': 'partial', 'complete': False,
                'observedAt': observed.isoformat(), 'source': table.get('source'),
                'collection': table.get('collection') or {},
                'meaning': '最新公告有界列表；未出现不代表无公告或无风险，标题不代表全文与利好'}
        for row in table.get("rows", []):
            if code_of(row.get("股票代码")) != code:
                continue
            base = {"source": table["source"], "observedAt": observed.isoformat(),
                    "reportPeriod": table.get("params", {}).get("date") or ""}
            try:
                first_seen = timestamp(row.get('_firstSeenAt') or table['observedAt'])
                if first_seen > observed:
                    raise ValueError('first observation follows this archive')
            except (ValueError, TypeError):
                covered[kind].append(False)
                output['gaps'].append(kind + ' 首次可知时间无效')
                continue
            base.update(firstSeenAt=first_seen.isoformat(),
                        eventId=row.get('_eventId') or _event_identity(kind, table.get('params') or {}, row))
            if kind in ("financials", "forecast"):
                published = publication_time(row.get("最新公告日期" if kind == "financials" else "公告日期"))
                if published is None or published > cutoff:
                    output["gaps"].append(kind + " 公告时间未知或尚未到可用时点")
                    covered[kind].append(False)
                    continue
                base["availableAt"] = max(published, first_seen).isoformat()
                base["publishedDate"] = str(row.get("最新公告日期" if kind == "financials" else "公告日期"))[:10]
            if kind == "financials":
                base.update(profit=number(row.get("净利润-净利润")), profitGrowthPct=number(row.get("净利润-同比增长")),
                            revenueGrowthPct=number(row.get("营业总收入-同比增长")), roePct=number(row.get("净资产收益率")),
                            cashPerShare=number(row.get("每股经营现金流量")), eps=number(row.get("每股收益")),
                            industry=row.get("所处行业"))
                finances.append(base)
            elif kind == "forecast":
                if (cutoff.date() - published.date()).days <= 120:
                    if not row.get('预告类型') or not row.get('预测指标'):
                        covered[kind].append(False)
                        output['gaps'].append('业绩预告类型或指标缺失，风险待核验')
                    base.update(type=str(row.get("预告类型") or "未知"), metric=str(row.get("预测指标") or "未知"),
                                changePct=number(row.get("业绩变动幅度")))
                    output["forecasts"].append(base)
            elif kind == 'disclosures':
                try:
                    published_day = date.fromisoformat(str(row.get('公告日期'))[:10])
                    if published_day > observed.date() or published_day > cutoff.date():
                        raise ValueError('future publication date')
                except (TypeError, ValueError):
                    covered[kind].append(False)
                    output['gaps'].append('公告日期无效或尚未可知')
                    continue
                title = str(row.get('公告标题') or '')
                categories = [('order', r'中标|合同|订单'), ('capital_action', r'回购|增持|重组|收购'),
                              ('industry', r'投产|量产|产业|投资|项目|技术|产品|批准|认证'),
                              ('policy', r'政策|补贴|补助')]
                category = next((name for name, pattern in categories if re.search(pattern, title)), None)
                scheduled = _announced_schedule(title)
                if scheduled:
                    category = category or 'scheduled'
                    base.update(eventDate=scheduled, eventDateBasis='explicit_announcement_title')
                if category is None:
                    continue
                base.update(code=code, category=category, impact='neutral', title=title, body='',
                    evidenceText=title, sourceUrl=row.get('公告链接'), publishedDate=published_day.isoformat(),
                    availableAt=first_seen.isoformat(), availabilityBasis='observed_public_listing_date_only',
                    evidenceScope='title_only', researchCandidate=True,
                    interpretation='公告主题待验证；不推断利好、履约结果或收益概率')
                output['disclosures'].append(base)
            else:
                try:
                    event_date = date.fromisoformat(str(row.get("解禁时间"))[:10])
                except ValueError:
                    covered[kind].append(False)
                    output['gaps'].append('解禁日期无效，不能视为无解禁')
                    continue
                if 0 <= (event_date - cutoff.date()).days <= 14:
                    ratio = number(row.get("占解禁前流通市值比例"))
                    if ratio is None or ratio < 0:
                        covered[kind].append(False)
                        output['gaps'].append('解禁比例缺失，事件风险待核验')
                    base.update(eventDate=event_date.isoformat(), shares=number(row.get("解禁数量")),
                                floatRatioPct=ratio * 100 if ratio is not None and ratio >= 0 else None,
                                availableAt=observed.isoformat(), availabilityBasis="first_observed; no publication timestamp")
                    output["unlocks"].append(base)
    if finances:
        output["financials"] = max(finances, key=lambda row: (row["reportPeriod"], row["publishedDate"]))
    else:
        output["gaps"].append("未取得该股票已披露财报，不能视为财务健康")
    output["coverage"] = {kind: bool(values) and all(values) for kind, values in covered.items()}
    output["gaps"] = list(dict.fromkeys(output["gaps"]))
    return output


def for_stocks(bundle, codes, cutoff):
    """Index source tables once, retaining identical for_stock coverage semantics."""
    unique = list(dict.fromkeys(code_of(code) for code in codes))
    unique = [code for code in unique if code]
    indexed = []
    for table in bundle.get('tables', []):
        by_code = {}
        for row in table.get('rows') or []:
            code = code_of(row.get('股票代码'))
            if code:
                by_code.setdefault(code, []).append(row)
        indexed.append((table, by_code))
    return {code: for_stock({**bundle, 'tables': [
        {**table, 'rows': index.get(code, [])} for table, index in indexed]}, code, cutoff) for code in unique}
