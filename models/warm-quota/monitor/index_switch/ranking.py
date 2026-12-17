"""Daily close ranking on a fixed panel of unadjusted mainland equity bars.

Each training row uses a signal at t, entry at t+1 open and marks at t+3,
t+4 and t+5. Only completed five-session outcomes enter the ridge estimates.
Scores are forecasts, not calibrated probabilities or instructions to trade.
"""
import numpy as np
import pandas as pd

from . import peer


WINDOW = 480
HORIZON = 5
REFIT = 5
MIN_NAMES = 150
# Trading calendar positions relative to 2020-01-02. These preserve the
# original five-session fits and twenty-session peer membership refreshes.
FIRST_FIT = 725
FIRST_PEER = 71


def _market(returns, valid):
    count = np.maximum(valid.sum(axis=1), 1)
    mean = np.where(valid, returns, 0.).sum(axis=1) / count
    breadth = ((returns > 0) & valid).sum(axis=1) / count
    r5 = pd.Series(mean).rolling(5).mean().to_numpy() * 5
    r20 = pd.Series(mean).rolling(20).mean().to_numpy() * 20
    b5 = pd.Series(breadth).rolling(5).mean().to_numpy()
    down = ((r5 < -.012) & (b5 < .47)) | (r20 < -.045)
    up = ((r5 > .012) & (b5 > .53)) | (r20 > .045)
    return np.column_stack((np.where(down, -1, up.astype(int)), mean, r5, r20, breadth, b5))


def _features(o, c, h, low, volume, returns, gap, valid, first):
    """Use complete 60-session spans. Keep float32 ties before ranking."""
    eligible = ((c.notna().rolling(60).sum() == 60).to_numpy()
                & (pd.DataFrame(valid).rolling(20).sum().to_numpy() >= 18)
                & valid & (np.abs(returns) < .095) & (np.abs(gap) < .11)
                & (h > low).to_numpy())
    eligible[:first] = False
    i, j = np.nonzero(eligible)
    x = np.empty((len(i), 20), dtype=np.float32)

    def add(k, v):
        x[:, k] = v.to_numpy()[i, j]

    daily = c.pct_change(fill_method=None)
    for k, n in enumerate((1, 2, 5, 10, 20, 60)):
        add(k, c.pct_change(n, fill_method=None))
    add(6, o / c.shift() - 1)
    add(7, (h - low) / c)
    add(8, (c - low) / (h - low))
    bottom = low.rolling(20).min()
    add(11, (c - bottom) / (h.rolling(20).max() - bottom))
    add(14, daily.clip(upper=0).rolling(20).std(ddof=0))
    amount = c * volume
    for k, n in enumerate((5, 20)):
        add(9 + k, c / c.rolling(n).mean() - 1)
        add(12 + k, daily.rolling(n).std(ddof=0))
        add(15 + k, volume / volume.rolling(n).mean())
        add(17 + k, amount / amount.rolling(n).mean())
    diff = c.diff()
    gain = diff.clip(lower=0).rolling(14).mean()
    loss = (-diff.clip(upper=0)).rolling(14).mean()
    add(19, 100 - 100 / (1 + gain / loss.replace(0, np.nan)))
    keep = np.isfinite(x).all(axis=1)
    return np.searchsorted(i[keep], np.arange(len(c) + 1)), j[keep], x[keep]


def _rank(values):
    ranks = pd.DataFrame(values).rank(axis=0, method="average").to_numpy()
    return 2 * (ranks - .5) / len(values) - 1


def _design(features, peers, market):
    x = _rank(features).astype(np.float32)
    q = peers.astype(float)
    missing = ~np.isfinite(q).all(axis=1)
    q[missing] = market[[1, 2, 4]]
    z = _rank(q)
    z[missing] = 0.
    f = np.column_stack((x, z))
    _, mean, r5, r20, breadth, b5 = market
    macro = np.clip([mean * 55, r5 * 23, r20 * 12, (breadth - .5) * 2, (b5 - .5) * 4], -2, 2)
    return np.column_stack((np.ones(len(f)), np.tile(macro, (len(f), 1)),
                            f, f * f - 1 / 3, f * (2 * breadth - 1),
                            z * x[:, [0, 2, 3]], z[:, 2] * x[:, 15]))


def _fees(fen, date, sell):
    """Per-order fees in fen, each component rounded half-up."""
    commission = np.maximum(500, (fen * 30 + 50000) // 100000)
    transfer = 1 if date >= '2022-04-29' else 2
    stamp = (50 if date >= '2023-08-28' else 100) if sell else 0
    return commission + (fen * transfer + 50000) // 100000 + (fen * stamp + 50000) // 100000


def _targets(t, ids, valid, gap, dates, op, close):
    sessions = slice(t + 1, t + 1 + HORIZON)
    ok = valid[sessions, ids].all(axis=0) & (np.abs(gap[t + 1, ids]) < .10)
    price = np.rint(np.nan_to_num(op[t + 1, ids]) * 100).astype(np.int64)
    ok &= price > 0
    lot = np.maximum(price[ok], 1) * 100
    shares = (1_000_000 + lot - 1) // lot * 100
    buy = price[ok] * shares
    sales = shares * np.rint(close[sessions, ids[ok]] * 100).astype(np.int64)
    cost = buy + _fees(buy, dates[t + 1], False)
    net = np.stack([s - _fees(s, dates[t + 1 + k], True) for k, s in enumerate(sales)]) / cost - 1
    marks = net[2:]
    return ok, np.column_stack(((marks > 0).mean(axis=0),
                                np.clip(marks, -.12, .12).mean(axis=0),
                                net.min(axis=0) <= -.05))


def _solve(gram):
    n = len(gram) - 3
    reg = np.eye(n) * (.015 * gram[0, 0])
    reg[0, 0] = 1e-6
    return np.linalg.solve(gram[:n, :n] + reg, gram[:n, n:])


def _order(ids, prediction, peers, market):
    if len(ids) < MIN_NAMES:
        return []
    p, m, loss = prediction.T
    score = m + .045 * (p - .5) - .04 * loss
    down = market[0] < 0
    ok = (p >= (.535 if down else .51)) & (m >= .002) & (loss <= .16)
    ok &= score >= (.004 if down else .001)
    if down:
        ok &= (market[4] >= .35) & (peers[:, 2] >= .5) & (peers[:, 1] > market[2])
    selected = np.flatnonzero(ok)
    return selected[np.lexsort((ids[selected], -score[selected]))][:15]


def evaluate(data, *, include_section=False):
    """Score the final close. Input rows must be complete sessions, in order."""
    dates, codes = data['dates'], data['codes']
    last = len(dates) - 1
    if last < FIRST_FIT or dates[0] != '2020-01-02' or np.any(dates[1:] <= dates[:-1]):
        raise ValueError("Expected an ordered trading calendar starting 2020-01-02")
    if np.any(codes[1:] <= codes[:-1]):
        raise ValueError("Expected unique stock codes in ascending order")
    fit = last - (last - FIRST_FIT) % REFIT
    first = fit - HORIZON - WINDOW + 1
    group_start = first - (first - FIRST_PEER) % 20
    # Start rolling statistics at the same date every time. Even tiny changes
    # in rolling variance can break ties in a cross-sectional rank.
    o, c, h, low, volume = (pd.DataFrame(data[k], dtype=float)
                            for k in ('open', 'close', 'high', 'low', 'volume'))
    prev = c.ffill().shift()
    returns = (c / prev - 1).to_numpy()
    gap = (o / prev - 1).to_numpy()
    valid = (volume.to_numpy() > 0) & (np.abs(returns) < .11)
    market = _market(returns, valid)
    peer_returns = np.where(valid & c.shift().notna().to_numpy(), returns, np.nan)
    offsets, indices, features = _features(o, c, h, low, volume, returns, gap, valid, first)
    op, close = o.to_numpy(), c.to_numpy()
    gram = None
    counts = np.zeros(3, dtype=int)
    current = int(market[last, 0]) + 1
    for day in range(group_start, last + 1, 20):
        end = min(day + 20, last + 1)
        members = peer.form(peer_returns[day - 60:day])
        peers = np.stack(peer.indicators(peer_returns[:end], members, day, end), axis=2)
        for t in range(max(first, day), min(end, fit - HORIZON + 1)):
            a, b = offsets[t:t + 2]
            ids = indices[a:b]
            if len(ids) < MIN_NAMES:
                continue
            ok, y = _targets(t, ids, valid, gap, dates, op, close)
            if len(y) < MIN_NAMES:
                continue
            f = _design(features[a:b], peers[t - day, ids], market[t])
            z = np.column_stack((f[ok], y))
            state = int(market[t, 0]) + 1
            if gram is None:
                gram = np.zeros((3, z.shape[1], z.shape[1]))
            # Each day carries equal weight regardless of eligible symbol count.
            gram[state] += (z.T @ z) / len(z)
            counts[state] += 1
    if gram is None:
        raise ValueError("Insufficient coverage for any complete training observations")
    result = dict(order=[], signals={}, down=bool(current == 0), fitDate=str(dates[fit]))
    a, b = offsets[last:last + 2]
    if include_section:
        # Optional, in-memory inputs for the registered overlay. Keep the
        # original JSON result and its truncated order unchanged by default.
        result['section'] = (indices[a:b], np.empty((0, 3), np.float32),
                             peers[-1, indices[a:b]], market[last])
    if a == b:
        return result
    ids = indices[a:b]
    today = peers[-1, ids]
    pooled = _solve(gram.sum(axis=0))
    beta = pooled
    if counts[current]:
        weight = counts[current] / (counts[current] + 120)
        beta = (1 - weight) * pooled + weight * _solve(gram[current])
    pred = (_design(features[a:b], today, market[last]) @ beta).astype(np.float32)
    pred[:, [0, 2]] = np.clip(pred[:, [0, 2]], 0, 1)
    if include_section:
        result['section'] = (ids, pred, today, market[last])
    result['order'] = [str(codes[ids[k]]) for k in _order(ids, pred, today, market[last])]
    path = np.cumprod(1 + returns[-5:, ids], axis=0)
    weak = path[-1] < path.mean(axis=0)
    for i, j in enumerate(ids):
        p, m, loss = pred[i]
        breadth = today[i, 2]
        result['signals'][str(codes[j])] = dict(
            p=float(p), m=float(m), l=float(loss), weak=bool(weak[i]),
            peer=float(breadth) if np.isfinite(breadth) else None)
    return result
