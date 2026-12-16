"""Offline checks for the scheduled, built-in strategy adapter."""
from contextlib import ExitStack
import unittest
from unittest.mock import patch

from src.services.yao_scout import strategy_channels as channels
from src.services.yao_scout.index_switch import index_snapshot


class IndexAdapterTests(unittest.TestCase):
    def setUp(self):
        self.run_data = {
            'generatedAt': '2026-11-19T10:30:10+08:00', 'scanSlot': '1030', 'official': True,
            'controls': [{'code': f'60000{i}'} for i in range(1, 9)],
        }
        self.snapshot = {'asof': '2026-11-18', 'route': 'defensive', 'cap': 3}
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.current = stack.enter_context(patch.object(index_snapshot, 'current', return_value=self.snapshot))
        self.shortlist = stack.enter_context(patch.object(index_snapshot, 'shortlist', return_value=[
            '600008', '600007', '600006']))
        stack.enter_context(patch.object(channels, '_base', return_value=({'valid': True}, None)))
        stack.enter_context(patch.object(channels, '_blocked_codes', return_value={'600008'}))
        stack.enter_context(patch.object(channels, '_sequences', return_value=([], 'no series')))
        stack.enter_context(patch.object(channels, 'select_potential_picks', return_value=[]))
        stack.enter_context(patch.multiple(channels.intraday_conviction,
            index_strength=lambda *args: None, watch_item=lambda *args: None,
            evaluate=lambda row, *args: ({'features': {'score': 10 - int(row['code'][-1])},
                                          'reasons': ['fixture'], 'evidence': []}, True)))

    def test_promote_only_intraday_matches_and_apply_cap(self):
        result = channels.build_strategy_publication(self.run_data)
        self.current.assert_called_once()
        self.shortlist.assert_called_once_with(self.snapshot)
        self.assertEqual([item['code'] for item in result['items']], ['600007', '600006', '600001'])
        self.assertEqual([item['rank'] for item in result['items']], [1, 2, 3])
        self.assertEqual(result['channels'][0]['diagnostics']['indexSwitch'],
                         dict(self.snapshot, approvedCount=3, matchedRanks={'600007': 2, '600006': 3}))
        evidence = [item['selectionEvidence']['indexSwitch'] for item in result['items']]
        self.assertEqual(evidence[0], dict(self.snapshot, hit=True, rank=2))
        self.assertEqual(evidence[-1], dict(self.snapshot, hit=False, rank=None))
        self.assertEqual(result['items'][0]['strategyMatches'][0]['rank'], 7)

    def test_preserve_requested_limit_and_cap_when_no_overlap(self):
        self.shortlist.return_value = ['600009']
        self.snapshot['cap'] = 2
        for n in (0, 1, 5):
            result = channels.build_strategy_publication(self.run_data, top_n=n)
            self.assertEqual([item['code'] for item in result['items']], ['600001', '600002'][:n])

    def test_missing_snapshot_preserves_prior_publication(self):
        self.current.return_value = None
        result = channels.build_strategy_publication(self.run_data)
        original = channels.build_strategy_publication(dict(self.run_data, official=False))
        self.assertEqual(result, original)
        self.assertEqual(len(result['items']), 5)
        self.shortlist.assert_not_called()

    def test_manual_custom_and_auction_do_not_read_snapshot(self):
        for changes in ({'official': False}, {'scanSlot': 'live'}, {'scanSlot': '0925'},
                        {'generatedAt': '2026-11-19T09:20:00+08:00'}):
            channels.build_strategy_publication(dict(self.run_data, **changes))
        channels.build_strategy_publication(self.run_data, strategy_id='flow_heat')
        custom = dict(id='user', baseStrategy='flow_heat', version='1', name='fixture', enabled=True)
        channels.build_strategy_publication(self.run_data, custom_rules=[custom])
        self.current.assert_not_called()
        self.shortlist.assert_not_called()
