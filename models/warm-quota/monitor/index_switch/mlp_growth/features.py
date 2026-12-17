"""MLP close inputs from completed, session-aligned, unadjusted mainland bars.

Use the OHLCV continuation of the research panel. Both cross-sectional ranks
and peer groups depend on the supplied universe, including its coverage.
No ranking or fill information from a subsequent session is needed.
"""
import numpy as np
import pandas as pd

from .. import peer


# The original graph re-forms every 20 sessions starting at offset zero
# on 2016-04-13. Our history begins 909 trading sessions later.
_FIRST = "2020-01-02"
_OFFSET = 909
_MIN_NAMES = 150
_WINDOW = 80  # 60 completed sessions before the start of a 20-session block.


def _observations(data):
    dates, codes = data["dates"], data["codes"]
    if (dates.ndim != 1 or len(dates) < _WINDOW + 1 or dates[0] != _FIRST
            or np.any(dates[1:] <= dates[:-1])):
        raise ValueError("MLP needs a complete trading calendar from 2020-01-02")
    if codes.ndim != 1 or len(codes) < _MIN_NAMES or np.any(codes[1:] <= codes[:-1]):
        raise ValueError("MLP needs a sorted unique stock universe")
    keys = ("open", "close", "high", "low", "volume", "cash", "shares", "action")
    if (any(data[key].shape != (len(dates), len(codes)) for key in keys)
            or data["action"].dtype != bool):
        raise ValueError("Invalid MLP price or action panel")
    op, cl, hi, lo, vol, cash, shares, action = (
        data[key][-_WINDOW-1:] for key in keys
    )
    quoted = (np.isfinite(op) & np.isfinite(cl) & np.isfinite(hi) & np.isfinite(lo)
              & np.isfinite(vol) & (vol > 0) & (lo > 0) & (lo <= np.minimum(op, cl))
              & (np.maximum(op, cl) <= hi))
    # Both an unknown adjustment and a missing adjacent close invalidate
    # that one-day return. Do not bridge a suspension using a future price.
    terms = (np.isfinite(cash) & np.isfinite(shares) & (cash >= 0) & (shares >= 1)
             & (action == ((cash > 0) | (shares > 1))))
    with np.errstate(invalid="ignore", divide="ignore"):
        base = (cl[:-1] - cash[1:]) / shares[1:]
        r, gap = cl[1:] / base - 1, op[1:] / base - 1
        ok = (quoted[1:] & quoted[:-1] & terms[1:] & (base > 0)
              & (np.abs(r) < .11) & (np.abs(gap) < .11)
              & (hi[1:] / base < 1.11) & (lo[1:] / base > .89))
    if (ok.sum(axis=1) < _MIN_NAMES).any():
        raise ValueError("Incomplete market coverage for MLP")
    prices = [np.where(quoted[1:], v[1:], np.nan) for v in (hi, lo, cl, vol)]
    return np.where(ok, r, np.nan), np.where(ok[-1], gap[-1], np.nan), *prices


def _ranks(r, gap, hi, lo, cl, vol):
    valid = np.isfinite(r)
    keep = (valid[-1] & (np.abs(r[-1]) < .095) & (np.abs(gap) < .11)
            & (vol[-1] > 0) & (hi[-1] > lo[-1])
            & (valid[-20:].sum(0) >= 18) & (valid[-60:].sum(0) >= 48)
            & (np.isfinite(vol[-20:]).sum(0) >= 15))
    ids = np.flatnonzero(keep)
    if len(ids) < _MIN_NAMES:
        raise ValueError("Insufficient eligible stocks for MLP")
    # Preserve the training arrays' reduction order for tied values.
    r, hi, lo, cl, vol = (np.ascontiguousarray(a[:, ids]) for a in (r, hi, lo, cl, vol))
    # Chain only observed, adjusted returns. Missing days are excluded from
    # volatility, breadth and peer estimates as in the OHLCV continuation.
    level = np.cumprod(1 + np.nan_to_num(r), axis=0)
    today = level[-1]
    with np.errstate(divide="ignore", invalid="ignore"):
        top = np.nanmax((hi[-20:] / cl[-20:]) * level[-20:], axis=0)
        bottom = np.nanmin((lo[-20:] / cl[-20:]) * level[-20:], axis=0)
        width = hi[-1] - lo[-1]
        raw = [today / level[-n-1] - 1 for n in (1, 2, 5, 10, 20, 60)]
        raw.extend([gap[ids], width / cl[-1], (cl[-1] - lo[-1]) / width])
        raw.extend(today / level[-n:].mean(0) - 1 for n in (5, 20))
        raw.append((today - bottom) / (top - bottom))
        raw.extend(np.nanstd(r[-n:], axis=0) for n in (5, 20))
        raw.append(np.nanstd(np.minimum(r[-20:], 0), axis=0))
        # TimingWatch supplies share volume but no turnover amount.
        amount = vol * (hi + lo + cl) / 3
        raw.extend(v[-1] / np.nanmean(v[-n:], 0) for v in (vol, amount) for n in (5, 20))
        delta = np.diff(level[-15:], axis=0)
        raw.append(np.maximum(delta, 0).sum(0) / np.abs(delta).sum(0))
    values = np.column_stack(raw)
    complete = np.isfinite(values).all(axis=1)
    ids = ids[complete]
    if len(ids) < _MIN_NAMES:
        raise ValueError("Insufficient finite features for MLP")
    ranks = pd.DataFrame(values[complete]).rank(axis=0, method="average").to_numpy()
    return ids, (2 * (ranks - .5) / len(ids) - 1).astype(np.float32)


def _combine(x, p, market):
    # Same order, fallback, scaling and clipping as the trained 44-input net.
    mean, r5 = market[:2]
    p1, p5, pb = np.where(np.isfinite(p), p, market[[0, 1, 3]]).T
    context = (market - np.array([0, 0, 0, .5, .5], np.float32)) * np.array(
        [50, 25, 12, 2, 4], np.float32)
    result = np.column_stack((
        x, p1 * 45, p5 * 20, 2 * pb - 1, (p1 - mean) * 45, (p5 - r5) * 18,
        np.broadcast_to(context, (len(x), 5)),
        x[:, [0, 2, 4, 8, 11, 13, 16, 18]] ** 2,
        x[:, [0, 2, 4, 11, 13, 18]] * context[3],
    ))
    if result.shape != (len(x), 44) or not np.isfinite(result).all():
        raise ValueError("Invalid MLP cross-section")
    return np.clip(result, -3, 3).astype(np.float32)


def build(data):
    """Return eligible column indices and the 44 model inputs at the last close."""
    r, gap, hi, lo, cl, vol = _observations(data)
    ids, x = _ranks(r, gap, hi, lo, cl, vol)
    t = len(r) - 1
    block = t - (len(data["dates"]) - 1 + _OFFSET) % peer.STEP
    members = peer.form(r[block-peer.LOOKBACK:block])
    neighbors = np.column_stack([a[0, ids] for a in peer.indicators(r, members, t, t + 1)])
    mean = np.nanmean(r[-20:], axis=1)
    breadth = (r[-5:] > 0).sum(1) / np.isfinite(r[-5:]).sum(1)
    market = np.asarray([mean[-1], mean[-5:].sum(), mean.sum(),
                         breadth[-1], breadth.mean()], dtype=np.float32)
    return ids, _combine(x, neighbors, market)
