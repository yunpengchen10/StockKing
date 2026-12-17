"""Read the desktop's registered lots and FIFO sale history. No broker, quote or signal inputs.

All unit amounts are integer 1/10000 of the instrument's native currency. Floating
point fields are conveniences for consumers. CNY totals never include HK or US lots.
No part of the ledger attests to actual cash, NAV, commissions or a complete account.
"""
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3

CST = timezone(timedelta(hours=8))
SYMBOL = re.compile(r"(?:[0-9]{6}\.(?:SH|SZ|BJ)|[0-9]{5}\.HK|[A-Z][A-Z0-9.-]{0,17}\.US)")
CURRENCY = {"SH": "CNY", "SZ": "CNY", "BJ": "CNY", "HK": "HKD", "US": "USD"}
MAX = 100_000_000_000


class _Invalid(ValueError):
    pass


def _check(condition, why="inconsistent"):
    if not condition:
        raise _Invalid(why)


def _integer(value, low=1, high=2**63-1):
    _check(type(value) is int and low <= value <= high)
    return value


def _date(text):
    _check(isinstance(text, str) and len(text) == 10)
    day = date.fromisoformat(text)
    _check(day.isoformat() == text and day.year >= 1900)
    return day


def _cutoff(asof):
    if asof is None:
        return datetime.now(CST)
    if isinstance(asof, datetime):
        return asof.astimezone(CST) if asof.tzinfo else asof.replace(tzinfo=CST)
    if isinstance(asof, str):
        asof = _date(asof)
    _check(isinstance(asof, date), "invalid_date")
    return datetime.combine(asof, time.max, CST)


def _file(root):
    if root is None:
        base = os.environ.get("LOCALAPPDATA")
        _check(base and Path(base).is_absolute(), "unconfigured")
        root = Path(base) / "Stock King" / "TimingWatch"
    root = Path(root)
    target = root if root.suffix.lower() == ".sqlite3" else root / "holdings-v1.sqlite3"
    _check(target.is_file(), "missing")
    return target.resolve(strict=True)


def _rows(path):
    # mode=ro still takes ordinary SQLite read locks. immutable=1 would risk stale pages.
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=1.0,
                                 isolation_level=None)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        try:
            tables = dict(db.execute("SELECT name,type FROM sqlite_master WHERE name IN "
                                     "('holding_meta','holding_lots','holding_history')"))
            _check(len(tables) == 3 and set(tables.values()) == {"table"}, "schema")
            meta = db.execute("SELECT singleton,revision FROM holding_meta").fetchall()
            _check(len(meta) == 1 and meta[0][0] == 1, "metadata")
            rev = _integer(meta[0][1], 0)
            lots = db.execute("SELECT id,symbol,name,bought,price_units,quantity,modified,active "
                              "FROM holding_lots ORDER BY id").fetchall()
            log = db.execute("SELECT revision,recorded_at,action,symbol,document "
                             "FROM holding_history ORDER BY revision").fetchall()
            _check(len(log) == rev, "history_gap")
            return rev, lots, log
        finally:
            db.rollback()


def _fields(symbol):
    _check(isinstance(symbol, str) and SYMBOL.fullmatch(symbol))
    code, venue = symbol.rsplit(".", 1)
    return dict(symbol=symbol, code=code, venue=venue, currency=CURRENCY[venue])


def _lot(lot_id, symbol, name, bought, price, quantity, change):
    # Registry validation mirrors the desktop. No fill price may be inferred.
    _check(isinstance(name, str) and name.strip() and len(name) <= 100 and not any(c in name for c in "\r\n\t"))
    day = _date(bought)
    _check(symbol.endswith(".US") or day.weekday() < 5)
    _integer(quantity, 1, MAX)
    _integer(price, 1, MAX)
    return dict(**_fields(symbol), id=_integer(lot_id), name=name, date=bought,
                price_units=price, price=price/10000, quantity=quantity,
                change=_integer(change), amount_units=quantity*price, amount=quantity*price/10000)


def _document_lot(doc, symbol, recorded_day):
    _check(isinstance(doc, dict) and doc["symbol"] == symbol)
    price = doc["price"]
    _check(type(price) in (int, Decimal) and 0 < price <= 10_000_000)
    units = Decimal(price) * 10000
    _check(units == int(units) and doc["date"] <= recorded_day)
    return _lot(doc["id"], symbol, doc["name"], doc["date"], int(units),
                doc["quantity"], doc["change"])


def _reconstruct(history, cutoff):
    """Validate desktop events against balances, including inactive tombstones."""
    book, active, cohorts, events, sales = {}, {}, {}, [], []
    for i, (rev, recorded, action, symbol, raw) in enumerate(history, 1):
        _check(_integer(rev) == i, "history_gap")
        stamp = datetime.fromisoformat(recorded)
        _check(stamp.tzinfo is not None)
        _check(stamp <= cutoff, "after_asof")
        day = stamp.astimezone(CST).date().isoformat()
        doc = json.loads(raw, parse_float=Decimal)
        _check(isinstance(doc, dict) and doc["symbol"] == symbol and _integer(doc["change"]) == rev)
        _check(action in ("add", "edit", "remove", "archive", "sell"), "unknown_action")
        event = dict(**_fields(symbol), revision=rev, recorded_at=recorded, action=action)
        ids = active.setdefault(symbol, set())
        if not ids:
            _check(action == "add")
            cohorts[symbol] = dict(first_revision=rev, sales=[], has_correction=False)
        cohort = cohorts[symbol]
        event["first_revision"] = cohort["first_revision"]
        if action in ("add", "edit", "sell"):
            detail = _document_lot(doc, symbol, day)
            event.update(detail)
        if action == "add":
            key = detail["id"]
            _check(key not in book)
            book[key] = dict(detail, active=1)
            ids.add(key)
        elif action == "edit":
            key = detail["id"]
            _check(key in ids)
            # SQL updates price, date and quantity but retains the original name.
            book[key] = dict(detail, name=book[key]["name"], active=1)
            cohort["has_correction"] = True
        elif action in ("remove", "archive"):
            # Neither action certifies a sale. Old desktop versions supported archive.
            removed = [_integer(doc["id"])] if action == "remove" else sorted(ids)
            _check(removed and all(k in ids for k in removed))
            event["lot_ids"] = removed
            if action == "remove":
                event["id"] = removed[0]
            for key in removed:
                ids.remove(key)
                book[key].update(active=0, change=rev)
            cohort["has_correction"] = True
        else:
            _check(detail["id"] == rev and isinstance(doc["allocations"], list))
            allocations = [_document_lot(v, symbol, day) for v in doc["allocations"]]
            _check(allocations and sum(a["quantity"] for a in allocations) == event["quantity"])
            eligible = sorted((book[k] for k in ids if book[k]["date"] < event["date"] or
                               (book[k]["date"] == event["date"] and event["currency"] != "CNY")),
                              key=lambda v: (v["date"], v["id"]))
            _check(len(allocations) <= len(eligible))
            remaining = event["quantity"]
            for a, lot in zip(allocations, eligible):
                _check(all(a[k] == lot[k] for k in ("id", "date", "price_units", "change")))
                n = a["quantity"]
                _check(n == min(remaining, lot["quantity"]))
                remaining -= n
                if n == lot["quantity"]:
                    lot.update(active=0, change=rev)
                    ids.remove(lot["id"])
                else:
                    lot["quantity"] -= n
            cost = sum(a["amount_units"] for a in allocations)
            event.update(allocations=allocations, gross_cost_units=cost, gross_cost=cost/10000,
                         proceeds=event["amount"], gross_pnl_units=event["amount_units"]-cost,
                         gross_pnl=(event["amount_units"]-cost)/10000, fees=None, net_pnl=None)
            sales.append(event)
            cohort["sales"].append(event)
        for key in ids:
            book[key]["change"] = rev
        events.append(event)
    return book, cohorts, events, sales


def _positions(rows, book, cohorts, day):
    groups = {}
    _check(len(rows) == len(book))
    seen = set()
    for row in rows:
        lot = _lot(*row[:7])
        key, symbol = lot["id"], lot["symbol"]
        _check(key not in seen and key in book)
        seen.add(key)
        _integer(row[7], 0, 1)
        _check(book[key]["active"] == row[7] and
               all(lot[k] == book[key][k] for k in ("symbol","name","date","price_units","quantity","change")))
        if row[7]:
            groups.setdefault(symbol, []).append(lot)
    positions, foreign = {}, []
    for symbol, lots in sorted(groups.items()):
        lots.sort(key=lambda a: (a["date"], a["id"]))
        fields = _fields(symbol)
        cny = fields["currency"] == "CNY"
        for lot in lots:
            lot["sellable"] = lot["quantity"] if not cny or lot["date"] < day else 0
        units = sum(a["amount_units"] for a in lots)
        qty = sum(a["quantity"] for a in lots)
        free = sum(a["sellable"] for a in lots)
        free_units = sum(a["sellable"]*a["price_units"] for a in lots)
        change = max(a["change"] for a in lots)
        cohort = cohorts[symbol]
        position = dict(**fields, **cohort, change=change, revision=change, quantity=qty,
                        name=lots[-1]["name"], amount_units=units, amount=units/10000,
                        cost=units/(10000*qty), sellable=free, sellable_amount=free_units/10000,
                        sellable_cost=free_units/(10000*free) if free else None,
                        todayQuantity=sum(a["quantity"] for a in lots if a["date"] == day),
                        first_bought=lots[0]["date"], last_bought=lots[-1]["date"],
                        lots=lots, lot_ids=[a["id"] for a in lots],
                        has_sale=bool(cohort["sales"]))
        if cny:
            _check(fields["code"] not in positions, "ambiguous_code")
            positions[fields["code"]] = position
        else:
            foreign.append(position)
    return positions, foreign


def _capital(path):
    """No preferences file is the only normal default. An invalid one blocks new risk."""
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('duplicate budget field')
        return result
    try:
        if path.stat().st_size>4096:return None,None
        doc=json.loads(path.read_bytes().decode('utf8'),object_pairs_hook=unique)
        if set(doc)!={'schema','capitalFen','revision'} or any(type(x) is not int for x in doc.values()):
            return None,None
        if (doc['schema']!=1 or not 1<=doc['revision']<2**63 or
                not 1000000<=doc['capitalFen']<=10000000000):
            return None,None
        return doc['capitalFen'],doc['revision']
    except FileNotFoundError:
        return 10000000,0
    except (OSError,ValueError,TypeError,RecursionError,AttributeError):
        return None,None


def read_registered(root=None, asof=None):
    """Current ledger only. Fail closed for an absent, changing or inconsistent source.

    root is TimingWatch or the exact SQLite path. asof is a Shanghai calendar day
    or a precise cutoff. A present-day registry is never backdated as historical data.
    """
    result = dict(ok=False, error=None, empty=None, revision=None, version=None, asof=None,
                  positions={}, foreign=[], history=[], sales=[], cash=None, nav=None,
                  capital=None, cost_total=None, realized_gross=None, realized_net=None)
    try:
        cutoff = _cutoff(asof)
        day = result["asof"] = cutoff.date().isoformat()
        rev, rows, log = _rows(_file(root))
        book, cohorts, history, sales = _reconstruct(log, cutoff)
        positions, foreign = _positions(rows, book, cohorts, day)
        fen,settings=_capital(_file(root).parent/'strategy-budget-v1.json')
        correction=max((e['revision'] for e in history if e['action'] in ('edit','archive','remove')), default=0)
        result.update(referenceCapital=fen/100 if fen else None, budgetRevision=settings,
                      peakKey=f'{settings}/{fen}/{correction}')
        digest = sha256(json.dumps([day, rev, rows, log, fen, settings], separators=(",", ":"),
                                   ensure_ascii=False).encode("utf-8")).hexdigest()
        result.update(ok=True, empty=not positions and not foreign, revision=rev,
                      version=f"{day}/{rev}/{digest}", positions=positions, foreign=foreign,
                      history=history, sales=sales,
                      cost_total=sum(p["amount_units"] for p in positions.values())/10000,
                      realized_gross=sum(x["gross_pnl_units"] for x in sales if x["currency"] == "CNY")/10000)
    except _Invalid as exc:
        result["error"] = str(exc)
    except sqlite3.Error as exc:
        result["error"] = "busy" if getattr(exc,"sqlite_errorcode",0) in (5,6) else "database"
    except OSError:
        result["error"] = "unavailable"
    except (ValueError, TypeError, KeyError, OverflowError, ArithmeticError, RecursionError):
        result["error"] = "invalid_data"
    return result


def same_version(root, version, asof=None):
    """Recheck immediately before using a decision, including a possible T+1 rollover."""
    latest = read_registered(root, asof)
    return bool(latest["ok"] and version and latest["version"] == version)
