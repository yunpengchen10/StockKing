"""Extend a local session-aligned, unadjusted daily panel after the closing bell."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import os
import re
import tempfile
from threading import Event
import time

import numpy as np
import requests


_CSI = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
_QQ = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
_REALTIME = "https://qt.gtimg.cn/q="
_EM = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_SINA = "https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData"
_TZ = timezone(timedelta(hours=8))
_BARS = ("open", "close", "high", "low", "volume")
_FIELDS = (*_BARS, "cash", "shares", "action")
_INDEX = {"csi300": "000300", "shanghai": "000001"}


def _symbols(codes):
    return [("sh" if code.startswith("6") else "sz") + code for code in codes]


def _snapshots(codes, day):
    """Only accept identified, timestamped post-close snapshots with trade volume."""
    result = {}
    symbols = _symbols(codes)
    with requests.Session() as client:
        client.trust_env = False
        for start in range(0, len(symbols), 80):
            group = symbols[start:start + 80]
            try:
                with client.get(_REALTIME + ",".join(group), allow_redirects=False, timeout=(4, 8),
                                headers={"User-Agent": "StockKingPublicQuotes/1.0",
                                         "Referer": "https://gu.qq.com/"}) as response:
                    if response.status_code != 200 or len(response.content) > 200000:
                        continue
                    text = response.content.decode("gb18030")
            except (requests.RequestException, UnicodeError):
                continue
            for sym, fields in re.findall(r'v_((?:sh|sz)[0-9]{6})="([^"]+)";', text):
                parts = fields.split("~")
                if sym not in group or len(parts) < 35 or parts[2] != sym[2:]:
                    continue
                try:
                    stamp = datetime.strptime(parts[30], "%Y%m%d%H%M%S").replace(tzinfo=_TZ)
                    op, cl, hi, lo, vol, prev = (float(parts[k]) for k in (5, 3, 33, 34, 6, 4))
                except ValueError:
                    continue
                if (stamp.date().isoformat() == day and stamp.hour >= 15 and stamp <= datetime.now(_TZ)
                        and np.isfinite([op, cl, hi, lo, vol, prev]).all()
                        and 0 < lo <= min(op, cl) <= max(op, cl) <= hi and vol > 0 and prev > 0):
                    result[sym[2:]] = ((op, cl, hi, lo, vol * 100), prev)
    return result


def _get(url, params):
    headers = {"User-Agent": "StockKingPublicQuotes/1.0",
               "Referer": {_CSI: "https://www.csindex.com.cn/", _QQ: "https://gu.qq.com/",
                           _EM: "https://data.eastmoney.com/", _SINA: "https://finance.sina.com.cn/"}[url]}
    with requests.Session() as client:
        client.trust_env = False
        for attempt in range(3):
            try:
                with client.get(url, params=params, headers=headers, timeout=(4, 8),
                                allow_redirects=False) as response:
                    if response.status_code in (401, 403, 429, 501):
                        raise PermissionError("Daily price service unavailable")
                    if response.status_code != 200 or not 1 < len(response.content) < 2000000:
                        raise ValueError("Invalid quotation response")
                    return response.json()
            except (ValueError, requests.RequestException):
                if attempt == 2:
                    raise
                time.sleep(0.5 * (attempt + 1))


def _index(code, start, end):
    data = _get(_CSI, dict(indexCode=code, startDate=start.replace("-", ""),
                           endDate=end.replace("-", "")))
    result = {}
    if not data.get("success"):
        raise ValueError("Index history unavailable")
    for row in data["data"]:
        day = datetime.strptime(row["tradeDate"], "%Y%m%d").date()
        key = day.isoformat()
        values = np.array([row[k] for k in ("open", "close", "high", "low")], dtype=float)
        op, cl, hi, lo = values
        if (row["indexCode"] != code or key in result or not start <= key <= end
                or day.weekday() >= 5 or not np.isfinite(values).all()
                or not 0 < lo <= min(op, cl) <= max(op, cl) <= hi):
            raise ValueError("Invalid index history")
        result[key] = (op, cl)
    return result


def _distributions(start, end):
    """Per-share gross dividend and share multiplier on the ex-date."""
    common = dict(reportName="RPT_SHAREBONUS_DET", pageSize=500,
                  columns="SECUCODE,SECURITY_CODE,BONUS_IT_RATIO,BONUS_RATIO,IT_RATIO,PRETAX_BONUS_RMB,"
                          "EQUITY_RECORD_DATE,EX_DIVIDEND_DATE,REPORT_DATE,ASSIGN_PROGRESS",
                  filter=f"(EX_DIVIDEND_DATE>='{start}')(EX_DIVIDEND_DATE<='{end}')",
                  sortTypes="1,1", sortColumns="EX_DIVIDEND_DATE,SECURITY_CODE")
    rows = []
    page = 1
    while True:
        data = _get(_EM, dict(common, pageNumber=page))
        if page == 1 and data.get("code") == 9201 and data.get("result") is None:
            return {}
        payload = data["result"]
        if not data["success"] or not payload or not 1 <= page <= payload["pages"] <= 100:
            raise ValueError("Invalid corporate action response")
        rows.extend(payload["data"])
        if page == payload["pages"]:
            break
        page += 1
    if len(rows) != payload["count"]:
        raise ValueError("Incomplete corporate actions")
    seen = set()
    events = {}
    for row in rows:
        code = row["SECURITY_CODE"]
        if not _valid_code(code):
            continue
        day = row["EX_DIVIDEND_DATE"][:10]
        key = (code, day, row["REPORT_DATE"])
        bonus, transfer, total, cash = (float(row[k] or 0) for k in
            ("BONUS_RATIO", "IT_RATIO", "BONUS_IT_RATIO", "PRETAX_BONUS_RMB"))
        if (key in seen or not start <= day <= end or row["ASSIGN_PROGRESS"] != "实施分配"
                or not row["EQUITY_RECORD_DATE"][:10] < day
                or not np.isfinite([bonus, transfer, total, cash]).all()
                or min(bonus, transfer, cash) < 0 or abs(bonus + transfer - total) > 1e-6):
            raise ValueError("Invalid corporate action record")
        seen.add(key)
        div, shares = events.get((code, day), (0., 1.))
        events[code, day] = div + cash / 10, shares + (bonus + transfer) / 10
    return events


def _action(day, extras):
    """Unknown adjustments invalidate returns instead of creating a synthetic gain."""
    if not extras:
        return 0., 1.
    if len(extras) == 1 and isinstance(extras[0], dict):
        row = extras[0]
        text = row.get("FHcontent") or ""
        if row.get("cqr") == day and text.startswith("10") and "配" not in text:
            bonus = sum(float(v) for v in re.findall(r"[送转](?:增)?([0-9.]+)股", text))
            cash = float(row.get("fh_sh") or 0)
            if (bonus or ("送" not in text and "转" not in text)) and np.isfinite(cash) and cash >= 0:
                return cash / 10, 1 + bonus / 10
    return np.nan, 1.


def _valid_code(code):
    return re.fullmatch(r"(?:000|001|002|003|600|601|603|605)[0-9]{3}", code)


def _suspended(symbol, day):
    # A missing daily bar alone cannot prove a halt. Require a dated zero-volume
    # record from a second provider. A transport failure is never a trading halt.
    rows = _get(_SINA, dict(symbol=symbol, scale=240, ma="no", datalen=640))
    matches = [row for row in rows if row["day"] == day]
    return len(matches) == 1 and float(matches[0]["volume"]) == 0


def _stock(code, start, days, previous, skip_primary):
    """Require an overlapping close and a row (or verified halt) for each date."""
    symbol = ("sh" if code.startswith("6") else "sz") + code
    rows = None
    if not skip_primary.is_set():
        try:
            data = _get(_QQ, {"param": f"{symbol},day,{start},{days[-1]},640,"})
        except PermissionError:
            skip_primary.set()
        except (requests.RequestException, ValueError):
            pass
        else:
            detail = data["data"][symbol]
            if data.get("code") != 0 or detail["qt"][symbol][2] != code:
                raise ValueError(f"Unverified symbol {code}")
            rows = detail["day"]
    if rows is None:
        # Sina reports shares, not lots, and does not carry embedded distributions.
        # Ex-date adjustment still comes from the independent market-wide report.
        history = _get(_SINA, dict(symbol=symbol, scale=240, ma="no", datalen=640))
        rows = [[row["day"], row["open"], row["close"], row["high"], row["low"],
                 float(row["volume"]) / 100] for row in history if start <= row["day"] <= days[-1]]
    bars = {}
    for row in rows:
        day = row[0]
        if day in bars or (day != start and day not in days):
            raise ValueError(f"Unexpected session for {code} on {day}")
        op, cl, hi, lo, vol = map(float, row[1:6])
        if (not np.isfinite([op, cl, hi, lo, vol]).all() or vol < 0
                or (vol and not 0 < lo <= min(op, cl) <= max(op, cl) <= hi)):
            raise ValueError(f"Invalid quotation for {code} on {day}")
        bars[day] = ((op, cl, hi, lo, vol * 100), row[6:])
    if np.isfinite(previous) and previous > 0:
        if start not in bars or abs(bars[start][0][1] - previous) > 1e-6:
            raise ValueError(f"Unadjusted close mismatch for {code} on {start}")
    for day in days:
        if day not in bars or bars[day][0][-1] == 0:
            if not _suspended(symbol, day):
                raise ValueError(f"Unconfirmed missing bar for {code} on {day}")
            bars[day] = ((np.nan,) * 5, bars.get(day, (None, []))[1])
    return bars


def _validate(panel):
    dates, codes = panel["dates"], panel["codes"]
    shape = (len(dates), len(codes))
    if (not all(shape) or dates.ndim != 1 or codes.ndim != 1
            or list(dates) != sorted(set(dates)) or len(set(codes)) != len(codes)
            or not all(map(_valid_code, codes)) or panel["action"].dtype != bool
            or any(panel[k].shape != shape for k in _FIELDS)
            or any(panel[k].shape != (len(dates), 2) for k in _INDEX)):
        raise ValueError("Invalid daily panel")
    for day in dates:
        if date.fromisoformat(day).weekday() >= 5:
            raise ValueError("Invalid session")


def refresh(data_dir: Path, asof: str) -> Path:
    """Append all confirmed trading days through asof, or leave history untouched."""
    target = date.fromisoformat(asof)
    now = datetime.now(_TZ)
    if target.isoformat() != asof or target > now.date() or (target == now.date() and now.hour < 15):
        raise ValueError("Session not closed")
    path = Path(data_dir) / "history.npz"
    stamp = path.stat()
    with np.load(path, allow_pickle=False) as archive:
        panel = dict(archive)
    _validate(panel)
    start = str(panel["dates"][-1])
    if start == asof:
        return path
    if target < date.fromisoformat(start) or (target - date.fromisoformat(start)).days > 640:
        raise ValueError("Invalid refresh range")
    overlap = panel["dates"][-3:].tolist()
    indexes = {k: _index(code, overlap[0], asof) for k, code in _INDEX.items()}
    dates = sorted(indexes["csi300"])
    if dates[:len(overlap)] != overlap or dates[-1] != asof or dates != sorted(indexes["shanghai"]):
        raise ValueError("Index trading dates incomplete or inconsistent")
    for key, quotes in indexes.items():
        if not np.allclose([quotes[day] for day in overlap], panel[key][-3:], atol=0.0001, rtol=0):
            raise ValueError("Index history changed at overlap")
    days = dates[len(overlap):]
    events = _distributions(days[0], days[-1])
    codes = panel["codes"]
    shape = (len(days), len(codes))
    extra = {k: np.empty(shape, dtype=bool if k == "action" else float) for k in _FIELDS}

    snapshots = _snapshots(codes, asof) if len(days) == 1 else {}
    skip_primary = Event()

    def collect(j):
        code = str(codes[j])
        previous = panel["close"][-1, j]
        if code in snapshots and (code, asof) not in events:
            values, prev = snapshots[code]
            if abs(previous - prev) <= 1e-6:
                return {asof: (values, [])}
        return _stock(code, start, days, previous, skip_primary)

    with ThreadPoolExecutor(max_workers=4) as pool:
        for j, bars in enumerate(pool.map(collect, range(len(codes)))):
            for i, day in enumerate(days):
                values, details = bars[day]
                for k, price in zip(_BARS, values):
                    extra[k][i, j] = price
                key = (codes[j], day)
                extra["action"][i, j] = bool(details) or key in events
                cash, shares = events[key] if key in events else _action(day, details)
                extra["cash"][i, j] = cash
                extra["shares"][i, j] = shares
    if not np.all(np.any(extra["volume"] > 0, axis=1)):
        raise ValueError("No confirmed stock trades")
    for key, quotes in indexes.items():
        extra[key] = np.array([quotes[day] for day in days])
    extra["dates"] = np.array(days)
    for key, values in extra.items():
        panel[key] = np.concatenate((panel[key], values))
    _validate(panel)
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".npz", delete=False) as handle:
        temp = Path(handle.name)
    try:
        np.savez_compressed(temp, **panel)
        if not os.path.samestat(stamp, path.stat()):
            raise ValueError("Concurrent history update")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)
    return path

