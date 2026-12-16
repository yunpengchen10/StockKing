"""Read-only adapter for the next session. No network, orders or model imports."""
from contextlib import closing
from datetime import date, timedelta, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import sqlite3

VERSION = "index-close-v1"
TZ = timezone(timedelta(hours=8))


def root():
    return Path(os.environ["LOCALAPPDATA"]) / "Stock King" / "TimingWatch"


def next_weekday(day):
    while True:
        day += timedelta(days=1)
        if day.weekday() < 5:
            return day


def select_route(five, twenty):
    # Returns are ratios. Resolve decimal cutoffs despite floating-point round-off.
    return "defensive" if (five <= -.015 + 1e-12 or twenty <= -.04 + 1e-12) else "original"


def current(now, folder=None):
    """Fail closed for bad data, mismatched dates and a missed refresh."""
    try:
        if now is None or now.utcoffset() is None:
            return None
        path = (Path(folder) if folder is not None else root() / "index-switch-v1") / "latest.json"
        if path.stat().st_size > 16_000_000:
            return None
        doc = json.loads(path.read_bytes())
        raw = doc["payload"].encode("utf-8")
        if sha256(raw).hexdigest() != doc["sha256"]:
            return None
        data = json.loads(raw)
        day = date.fromisoformat(data["asof"])
        if (data["version"] != VERSION or day.weekday() >= 5 or
                next_weekday(day) != now.astimezone(TZ).date() or
                any(date.fromisoformat(data[k]) > day for k in ("fitDate", "exitFitDate")) or
                not all(math.isfinite(data[k]) for k in ("five", "twenty")) or
                data["route"] != select_route(data["five"], data["twenty"]) or
                type(data["cap"]) is not int or data["cap"] not in (1, 2, 3) or
                len(set(data["order"])) != len(data["order"]) or len(data["order"]) > 15 or
                not all(re.fullmatch(r"[0-9]{6}", c) and c in data["stocks"]
                        and c in data["conflicts"] for c in data["order"])):
            return None
        return data
    except (KeyError, ValueError, TypeError, OSError, AttributeError, OverflowError, RecursionError):
        return None


def _held():
    path = root() / "holdings-v1.sqlite3"
    if not path.exists():
        return set()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.5)) as conn:
        conn.execute("PRAGMA query_only=ON")
        return {s.split(".")[0] for s, in conn.execute(
            "SELECT DISTINCT symbol FROM holding_lots WHERE active=1 AND quantity>0")}


def shortlist(snapshot, held=None):
    """Skip owned or highly correlated names, then stop at the daily and portfolio limits."""
    if not snapshot:
        return []
    try:
        held = _held() if held is None else set(held)
        capacity = min(5 - len(held), snapshot["cap"])
        result = []
        for code in snapshot["order"]:
            if len(result) >= capacity:
                break
            if code in held or not held.issubset(snapshot["codes"]):
                continue
            if not (held | set(result)).intersection(snapshot["conflicts"][code]):
                result.append(code)
        return result
    except (sqlite3.Error, KeyError, ValueError, TypeError, AttributeError, OSError):
        return []
