"""Build a dated snapshot of the frozen close model. No access to personal accounts."""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import tempfile

from .index_snapshot import TZ, VERSION, select_route


def exit_predictions(data):
    import numpy as np
    from . import features, exit_fit

    dates = data["dates"]
    model = features.build(dates, data["codes"], data)
    active = (data["volume"] > 0) & (data["close"] > 0)
    op, cl = [np.rint(100 * np.nan_to_num(data[key])).astype(np.int64) for key in ("open", "close")]
    prev = np.roll(cl, 1, axis=0)
    prev[0] = 0
    valid = active & (op > 0) & (prev > 0) & (np.abs(op / np.maximum(prev, 1) - 1) <= .11)
    sellable = valid & ~data["action"] & (op > (90 * prev + 50) // 100)
    sellable &= ~((dates[:, None] < "2026-07-06") & (op == (95 * prev + 50) // 100))
    labels = exit_fit.label_arrays(dates, op, cl, active, sellable, data["action"])
    first = int(np.searchsorted(dates, "2023-01-01")) - 1
    prediction, meta = exit_fit.walk(model["x"], model["trade_state"], labels, active, first)
    return prediction, model["trade_state"], model["market_state"], meta["fit_indices"]


def _conflicts(data, order):
    import numpy as np
    import pandas as pd

    names = data["codes"].tolist()
    closes = pd.DataFrame(data["close"])
    daily = (closes / closes.ffill().shift() - 1).to_numpy()
    daily = np.where((data["volume"] > 0) & (np.abs(daily) < .11), daily, np.nan)[-60:]
    result = {}
    for code in order:
        j = names.index(code)
        block = result[code] = []
        for i, other in enumerate(names):
            pair = daily[:, [i, j]]
            common = np.isfinite(pair).all(axis=1)
            if common.sum() < 45:
                block.append(other)
                continue
            a, b = pair[common].T
            a, b = a - a.mean(), b - b.mean()
            corr = a @ b / max(np.linalg.norm(a) * np.linalg.norm(b), 1e-12)
            if corr >= .65:
                block.append(other)
    return result


def _peaks(dates, closes, events):
    # Suffix maxima give exact close peaks from any entry date, without reading the holdings DB.
    levels = []
    highest = 0.
    last_action = None
    for day, px, action in zip(dates[::-1], closes[::-1], events[::-1]):
        if px > highest:
            levels.append([str(day), float(px)])
            highest = px
        if action:
            last_action = str(day)
            break
    return levels, last_action


def build(data):
    import numpy as np
    from . import ranking

    dates, codes = data["dates"], data["codes"]
    if dates[0] != "2020-01-02" or len(dates) < 728 or list(dates) != sorted(set(dates)):
        raise ValueError("Wrong session anchor or incomplete training window")
    if not all(np.isfinite(data[k][-21:]).all() and (data[k][-21:] > 0).all()
               for k in ("csi300", "shanghai")):
        raise ValueError("Invalid index prices")
    if (data["volume"][-1] > 0).sum() < 150:
        raise ValueError("Insufficient coverage")
    base = ranking.evaluate(data)
    pred, regimes, states, fits = exit_predictions(data)

    def avg(n):
        return float(sum(data[k][-1, 1] / data[k][-1-n, 1] - 1 for k in ("csi300", "shanghai")) / 2)

    five, twenty = avg(5), avg(20)
    route = select_route(five, twenty)
    stocks = {}
    for j, symbol in enumerate(codes):
        if not np.isfinite(pred[-1, j, :2]).all() or data["action"][-1, j]:
            continue
        code = str(symbol)
        path = data["close"][:, j]
        levels, event = _peaks(dates, path, data["action"][:, j])
        stocks[code] = dict(close=float(path[-1]), hold=float(pred[-1, j, 0]),
                            downRisk=float(pred[-1, j, 1]), base=base["signals"].get(code),
                            peaks=levels, lastAction=event)
    order = [c for c in base["order"] if c in stocks]
    return dict(version=VERSION, asof=str(dates[-1]), priorDay=str(dates[-2]),
                fitDate=base["fitDate"], exitFitDate=str(dates[fits[-1, 0]]),
                five=five, twenty=twenty, route=route, cap=int(regimes[-1]) + 2,
                down=base["down"], stocks=stocks, order=order, codes=codes.tolist(),
                conflicts=_conflicts(data, order))


def save(folder, snapshot):
    folder = Path(folder)
    payload = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(payload.encode("utf8")).hexdigest()
    with tempfile.NamedTemporaryFile("w", encoding="utf8", dir=folder, delete=False) as stream:
        tmp = Path(stream.name)
        json.dump(dict(payload=payload, sha256=digest), stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.replace(tmp, folder / "latest.json")
    finally:
        tmp.unlink(missing_ok=True)
    return digest


def refresh_close(folder, now):
    """Run inside after-close feedback only. Never use a partially completed session."""
    if now.utcoffset() is None:
        raise ValueError("Missing exchange timezone")
    local = now.astimezone(TZ)
    if local.weekday() >= 5 or local.hour < 15:
        return "outside_window"
    target = local.date().isoformat()
    if local.date() != datetime.now(TZ).date():
        raise ValueError("Invalid refresh date")
    from .feeds import refresh
    import numpy as np
    with np.load(refresh(folder, target), allow_pickle=False) as z:
        data = dict(z)
    if data["dates"][-1] != target:
        raise ValueError("No verified closes for today")
    snapshot = build(data)
    save(folder, snapshot)
    return {"asof": target, "route": snapshot["route"], "cap": snapshot["cap"],
            "fit": snapshot["fitDate"], "exitFit": snapshot["exitFitDate"]}
