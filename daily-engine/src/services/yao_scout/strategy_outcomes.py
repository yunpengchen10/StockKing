"""Independent T+1 reference-price statistics for actually published channel hits."""
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation

from .daily_observation_outcomes import read_verified_close
from .intraday_evidence import SHANGHAI, _datetime
from .signal_learning import _default_calendar


def _counts():
    return {'total': 0, 'observed': 0, 'up': 0, 'bigUp': 0, 'bigDown': 0,
            'notDue': 0, 'calendarPending': 0, 'missingEvidence': 0}


def summarize_strategy_outcomes(documents, data_dir, *, as_of=None, calendar=_default_calendar,
                                close_reader=read_verified_close):
    now = _datetime(as_of) if as_of is not None else datetime.now(SHANGHAI)
    dates, prices, groups = {}, {}, {}
    first_seen = set()
    observed_days = {}
    publications = [doc for doc in documents if doc.get('status') == 'published' and doc.get('ruleSnapshots')]
    for doc in sorted(publications, key=lambda doc: (_datetime(doc.get('publishedAt') or doc['asOf']),
                                                       _datetime(doc['asOf']), doc.get('runId', ''))):
        day = _datetime(doc['asOf']).date()
        snapshots = {(rule['id'], rule['version']): rule for rule in doc['ruleSnapshots']}
        channels = {}
        for channel in doc.get('channels', []):
            identity = (channel['id'], channel['version'])
            rule = snapshots.get(identity, {})
            base = rule.get('baseRule') or {}
            base_id = base.get('id') or rule.get('baseStrategy')
            base_version = base.get('version')
            if base_id and not base_version:
                frozen_versions = {v for i, v in snapshots if i == base_id}
                if len(frozen_versions) == 1:
                    base_version = frozen_versions.pop()
            key = (*identity, base_id, base_version)
            channels[identity] = key
            observed_days.setdefault(key, set())
            groups.setdefault(key, {'id': key[0], 'name': channel['name'], 'version': key[1],
                                    'baseId': base_id, 'baseVersion': base_version,
                                    'baseName': base.get('name') or base_id,
                                    **_counts(), 'firstPerStockDay': _counts()})
        for row in doc.get('items', []):
            matches = {(match['id'], match['version']) for match in row.get('strategyMatches', [])}
            hits = [channels[identity] for identity in matches if identity in channels]
            if not hits:
                continue
            counters = []
            first_hits = []
            for key in hits:
                counters.append(groups[key])
                identity = (key, row['code'], day)
                if identity not in first_seen:
                    first_seen.add(identity)
                    first_hits.append(key)
                    counters.append(groups[key]['firstPerStockDay'])
            for counter in counters:
                counter['total'] += 1
            if day >= now.date():
                for counter in counters:
                    counter['notDue'] += 1
                continue
            if day not in dates:
                dates[day] = next((d for d in calendar(day, day + timedelta(days=30)) if d > day), None)
            target = dates[day]
            if target is None:
                for counter in counters:
                    counter['calendarPending'] += 1
                continue
            if datetime.combine(target, time(15), SHANGHAI) > now:
                for counter in counters:
                    counter['notDue'] += 1
                continue
            price_key = (row['code'], target.isoformat())
            if price_key not in prices:
                prices[price_key] = close_reader(data_dir, *price_key, now)
            evidence = prices[price_key]
            if evidence.get('status') != 'verified' or evidence.get('price_basis') != 'unadjusted':
                continue
            try:
                close, baseline = Decimal(str(evidence['close'])), Decimal(str(row['price']))
                if not close.is_finite() or not baseline.is_finite() or min(close, baseline) <= 0:
                    continue
            except (InvalidOperation, KeyError):
                continue
            for key in first_hits:
                observed_days[key].add(day)
            for group in counters:
                group['observed'] += 1
                group['up'] += int(close > baseline)
                group['bigUp'] += int(close >= baseline * Decimal('1.05'))
                group['bigDown'] += int(close <= baseline * Decimal('0.95'))
    for key, group in groups.items():
        unique = group['firstPerStockDay']
        unique['observedDays'] = len(observed_days[key])
        for counts in (group, unique):
            counts['missingEvidence'] = counts['total'] - counts['observed'] - counts['notDue'] - counts['calendarPending']
    return {'asOf': now.isoformat(), 'groups': list(groups.values())}
