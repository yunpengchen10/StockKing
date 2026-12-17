"""Close-only warm-market substitution. No account state, order entry or I/O."""
import numpy as np
import pandas as pd

VERSION = 'warm-quota-v1'


def _percentile(x):
    return pd.Series(x).rank(pct=True, method='average').fillna(.5).to_numpy()


def _number(x):
    return float(x) if np.isfinite(x) else None


def choose(asof, codes, ix, win, edge, loss, peer, market, valid, down, safety, nl,
           up, old, volup, tails, c, op, prev, prior_high, v20, has_action,
           action, location, pressure, flow):
    """Select a single signal date, without truncation or account-specific filters.

    codes, valid, down and safety span the full pool. All other stock vectors
    are aligned to the *unfiltered* daily model index ix, including nl. Use
    completed-session features only. No filtering before percentile ranks.
    """
    ix = np.asarray(ix, dtype=np.int64)
    valid, safety = np.asarray(valid, bool), np.asarray(safety, bool)
    down = np.asarray(down)
    up, old, volup, tails = map(float, (up, old, volup, tails))
    recovery = up >= .55 and up-old >= .15 and volup >= .55 and tails < .05
    warm = up >= .50 and volup >= .50 and tails < .05 and (up >= old or old >= .50)
    result = dict(version=VERSION, asof=str(asof), order=[], baseCount=0,
                  warm=bool(warm or recovery), route='empty', kind='',
                  eligible=len(ix), recovery=bool(recovery), improved=bool(warm),
                  breadth=_number(up), previousBreadth=_number(old),
                  volumeBreadth=_number(volup), tailDown=_number(tails))
    if len(ix) < 150:
        return result
    win, edge, loss = map(np.asarray, (win, edge, loss))
    peer = np.asarray(peer)
    score = edge + .045*(win-.5) - .04*loss
    pc, sc = .51, .001
    ok = np.isfinite(score)
    if market[0] < 0:
        pc += .025
        sc += .003
        ok &= (market[4] >= .35) & (peer[:,2] >= .5) & (peer[:,1] > market[2])
    keep = np.flatnonzero(ok & (win >= pc) & (edge >= .002) & (loss <= .16)
                          & (score >= sc) & valid[ix])
    if len(keep):
        order = keep[np.lexsort((ix[keep], -score[keep]))]
        result.update(route='base', baseCount=len(order),
                      order=[str(codes[i]) for i in ix[order]])
        return result
    if not result['warm']:
        return result

    # Inclusive thresholds and ties match the research variant called quota.
    # A missing peer observation contributes a neutral percentile, never a pass.
    riskok = np.isfinite(score) & (loss <= .19) & (down[ix] < .25) & ~safety[ix]
    cross = (.40*_percentile(score) + .15*_percentile(nl)
             + .15*_percentile(peer[:,0]) + .10*_percentile(peer[:,2])
             + .10*_percentile(pressure) + .10*_percentile(flow))
    positive = (c > op) & (c > prev) & ~action
    breakout = riskok & positive & (c > prior_high) & (v20 >= 1.3) & ~has_action
    group = (riskok & positive & (peer[:,2] >= .65) & (peer[:,0] >= .01)
             & (location >= .6) & (v20 >= 1))
    extra = np.flatnonzero((breakout | group) & (score >= 0) & (cross >= .65) & valid[ix])
    if len(extra):
        best = extra[np.lexsort((ix[extra], -cross[extra]))[0]]
        chosen = str(codes[ix[best]])
        evidence = dict(score=_number(score[best]), cross=_number(cross[best]),
                        volumeRatio=_number(v20[best]), priorHigh=_number(prior_high[best]),
                        loss=_number(loss[best]), downRisk=_number(down[ix[best]]),
                        peerBreadth=_number(peer[best,2]), peerReturn=_number(peer[best,0]),
                        closeLocation=_number(location[best]), alternatives=int(len(extra)))
        result.update(order=[chosen], route='fallback',
                      kind='breakout' if breakout[best] else 'group', evidence=evidence)
    return result


def _entry_edge(panel, model, snap, ix):
    """Include action-day names in percentile ranks even if untradeable."""
    from . import dynamic_fit
    dyn = snap['dynamic']
    dates = panel['dates']
    last = len(dates) - 1
    first = int(np.searchsorted(dates, dynamic_fit.START))
    fit = last - (last - first) % 5
    if first > last or dates[first] != dynamic_fit.START or dyn['fitDate'] != dates[fit]:
        raise ValueError('Nonlinear fit date mismatch')
    values = np.array([dyn['stocks'].get(str(panel['codes'][j]), {}).get('edge', np.nan)
                       for j in ix], dtype=np.float32)
    if not np.isfinite(values).all():
        # The saved stock map omits invalid exits and corporate actions. Only
        # those sessions need a second fit for the full nonlinear cross-section.
        edge = dynamic_fit._entry_forecast(panel, model, fit, last)[ix, 0]
        keep = np.isfinite(values)
        if not np.isfinite(edge).all() or not np.allclose(edge[keep], values[keep], rtol=0, atol=1e-6):
            raise ValueError('Nonlinear edge mismatch')
        values = edge
    return values


def build(panel, snap, model):
    """Generate a fresh daily overlay without changing either source snapshot."""
    from . import ranking
    dates, codes = panel['dates'], panel['codes']
    asof = str(dates[-1])
    if (len(codes) != 440 or snap['asof'] != asof or snap['codes'] != codes.tolist()
            or snap['dynamic']['asof'] != asof
            or not np.array_equal(model['dates'], dates)
            or not np.array_equal(model['codes'], codes)):
        raise ValueError('Quota input identity mismatch')
    baseline = ranking.evaluate(panel, include_section=True)
    ix, pred, peer, market = baseline['section']
    valid = np.zeros(len(codes), bool)
    down = np.full(len(codes), np.nan)
    action = panel['action'][-1]
    for j, symbol in enumerate(codes):
        c = str(symbol)
        stock = snap['stocks'].get(c)
        if stock is None or action[j]:
            continue
        risk = stock['downRisk']
        if not np.isfinite([risk, stock['hold']]).all() or not 0 <= risk <= 1:
            raise ValueError('Invalid exit risk')
        valid[j], down[j] = True, risk
    if (baseline['fitDate'] != snap['fitDate']
            or [c for c in baseline['order'] if c in snap['stocks']] != snap['order']):
        raise ValueError('Original daily order mismatch')
    for pos, j in enumerate(ix):
        if not valid[j]:
            continue
        code = str(codes[j])
        base = snap['stocks'][code]['base']
        if (not base or code not in snap['dynamic']['stocks']
                or not np.allclose(pred[pos], [base['p'], base['m'], base['l']], rtol=0, atol=1e-6)):
            raise ValueError('Incomplete or inconsistent daily section')
    x = model['x']
    keys = {name: i for i, name in enumerate(model['names'])}
    def field(name):
        return x[-1, ix, keys[name]]
    def measure(name, at=-1):
        return float(x[at, 0, keys[name]])

    # Historical replays pass point-in-time listing/risk masks. Live name
    # warnings are checked separately on the actual intraday quote.
    safety = np.asarray(model.get('quotaSafety', np.zeros(len(codes), bool)), dtype=bool)
    if safety.shape != valid.shape:
        raise ValueError('Incorrect quota safety mask shape')
    volume = panel['volume']
    result = choose(
        asof, codes, ix, *pred.T, peer, market, valid, down, safety,
        _entry_edge(panel, model, snap, ix),
        measure('breadth_1'), measure('breadth_1',-2),
        measure('volume_breadth_1'), measure('tail_down_1'),
        panel['close'][-1,ix], panel['open'][-1,ix], panel['close'][-2,ix],
        np.max(panel['high'][-21:-1,ix], axis=0),
        volume[-1,ix] / np.maximum(1, np.mean(volume[-21:-1,ix], axis=0)),
        panel['action'][-21:,ix].any(axis=0), action[ix],
        field('close_location'), field('close_pressure'), field('money_flow_5'))
    result['fitDate'] = baseline['fitDate']
    result['entryFitDate'] = snap['dynamic']['fitDate']
    if result['order'][:len(snap['order'])] != snap['order']:
        raise ValueError('Untruncated list lost original prefix')
    return result
