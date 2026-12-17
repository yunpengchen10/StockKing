"""Audit published daily aggregates using only the Python standard library."""
import csv
from collections import Counter
from itertools import accumulate
from pathlib import Path
from math import isclose

HERE = Path(__file__).resolve().parent
START = 10_000_000  # fen

def load(name):
    with (HERE / (name + '.csv')).open(encoding='utf-8', newline='') as stream:
        return list(csv.DictReader(stream))

def require(flag, detail):
    if not flag:
        raise ValueError(detail)

def check_period(row, daily, lo, hi):
    part = daily[lo:hi]
    name = (row['scope'], row['period'])
    def prior(col, default=0):
        return float(daily[lo - 1][col]) if lo else default
    def total(col):
        return sum(int(r[col]) for r in part)
    def compare(field, value):
        require(isclose(float(row[field]), value, abs_tol=1e-8, rel_tol=0), (name, field, row[field], value))
    require((row['start'], row['end']) == (part[0]['date'], part[-1]['date']), name)
    path = [prior('equity_fen', START)] + [int(r['equity_fen']) for r in part]
    realized = int(part[-1]['realized_fen']) - prior('realized_fen')
    floating = int(part[-1]['unrealized_fen']) - prior('unrealized_fen')
    require(path[-1] - path[0] == realized + floating, name)
    compare('days', len(part))
    compare('initial', path[0] / 100)
    compare('final', path[-1] / 100)
    compare('net', (path[-1] - path[0]) / 100)
    compare('realized', realized / 100)
    compare('changeFloat', floating / 100)
    compare('fees', total('fees_fen') / 100)
    compare('ret', path[-1] / path[0] - 1)
    compare('dd', max(1 - nav / peak for nav, peak in zip(path, accumulate(path, max))))
    for metric, field in [('csi', 'csi300_factor'), ('sh', 'shanghai_factor')]:
        compare(metric, float(part[-1][field]) / prior(field, 1) - 1)
    compare('daysFlat', sum(int(v['positions']) == 0 for v in part))
    compare('opened', total('entries'))
    wins, closed = total('wins'), total('wins') + total('losses')
    compare('wins', wins)
    compare('closed', closed)
    if closed:
        compare('win', wins / closed)
    else:
        require(not row['win'], name)

def main():
    daily = load('daily')
    dates = [r['date'] for r in daily]
    require(dates == sorted(set(dates)) and len(dates) == 958, 'daily dates')
    require((dates[0], dates[-1]) == ('2023-01-03', '2026-12-16'), 'window')
    for r in daily:
        require(int(r['equity_fen']) == START + int(r['realized_fen']) + int(r['unrealized_fen']), r['date'])
        base, n = int(r['base_names']), int(r['names'])
        require(0 <= n <= 440 and (n == base or (base == 0 and n == 1)), r['date'])
    def total(field):
        return sum(int(r[field]) for r in daily)
    require(total('win_fen') + total('loss_fen') == int(daily[-1]['realized_fen']), 'closed rounds')
    require(total('fallbacks') == 17 and total('fallback_fen') == 1_694_748, 'fallback exits')
    require(total('names') - total('base_names') == 19, 'fallback nominations')
    require(total('legacy_names') == 4222 and total('base_names') == 21330, 'original lists')
    require([d['signal_date'] for d in daily] == ['2022-12-30'] + dates[:-1], 'signal lag')
    routes = Counter()
    for r in daily:
        if int(r['base_names']):
            routes['base'] += 1
        elif int(r['names']):
            require(r['warm_signal'] == '1', r['date'])
            routes[r['fallback_kind']] += 1
        else:
            routes['warm_empty' if int(r['warm_signal']) else 'cold_empty'] += 1
    require(routes == {'base':377, 'warm_empty':178, 'cold_empty':384, 'group':18, 'breakout':1}, routes)
    rows = load('periods')
    sizes = Counter(r['scope'] for r in rows)
    require(sizes == {'total': 1, 'year': 4, 'month': 48, 'five': 192}, 'coverage')
    for scope in sizes:
        lo = 0
        for row in (r for r in rows if r['scope'] == scope):
            hi = dates.index(row['end']) + 1
            require(hi > lo, 'overlap')
            if scope == 'five':
                require(hi == min(lo + 5, len(daily)), 'five-session boundary')
            if scope in ('month', 'year'):
                require(all(d.startswith(row['period']) for d in dates[lo:hi]), 'calendar boundary')
            check_period(row, daily, lo, hi)
            lo = hi
        require(lo == len(daily), 'uncovered dates')
    for row in load('variants') + load('stress'):
        require(abs(float(row['final']) / (START / 100) - 1 - float(row['ret'])) < 1e-8, row['model'])
    for row in load('variants'):
        if row['model'] in ('quota', 'legacy'):
            field = 'equity_fen' if row['model'] == 'quota' else 'legacy_fen'
            require(int(daily[-1][field]) == round(100 * float(row['final'])), field)
    print('OK: 958 sessions, 245 periods, 19 nominations, 17 fallback rounds.')
    print('Ending equity: %.2f CNY. Total return: %+.2f%%.' %
          (int(daily[-1]['equity_fen']) / 100, 100 * (int(daily[-1]['equity_fen']) / START - 1)))

if __name__ == '__main__':
    main()
