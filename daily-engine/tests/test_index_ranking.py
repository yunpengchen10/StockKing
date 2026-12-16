"""Offline tests for index_switch.ranking. Only generated bars are used."""
import json
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from src.services.yao_scout.index_switch import ranking


def _panel():
    rng = np.random.default_rng(876)
    n, count = 731, 175
    dates = pd.bdate_range("2020-01-02", periods=n).strftime("%Y-%m-%d").to_numpy(dtype=str)
    codes = np.asarray([f"{i + 1:06d}" for i in range(count)])
    close = 20 * np.exp(np.cumsum(rng.normal(0, .012, (n, count)), axis=0))
    op = close * (1 + rng.normal(0, .005, close.shape))
    return dict(dates=dates, codes=codes, open=op, close=close,
                high=np.maximum(op, close) * 1.01, low=np.minimum(op, close) * .99,
                volume=rng.integers(100, 100_000, close.shape).astype(float))


class RankingTests(unittest.TestCase):
    def test_schedule_and_causal_labels(self):
        data = _panel()
        for n, expected in ((730, 725), (731, 730)):
            frame = {k: v[:n] for k, v in data.items()}
            with patch.object(ranking, "_targets", wraps=ranking._targets) as target:
                result = ranking.evaluate(frame)
            json.dumps(result, allow_nan=False)
            self.assertEqual(result["fitDate"], data["dates"][expected])
            rows = [call.args[0] for call in target.call_args_list]
            self.assertEqual(rows, list(range(expected - 484, expected - 4)))
            self.assertEqual(rows[-1] + 5, expected)
            self.assertGreater(len(result["signals"]), len(result["order"]))
            self.assertTrue(set(result["order"]) <= set(result["signals"]))
            self.assertLessEqual(len(result["order"]), 15)

    def test_sparse_last_close_keeps_risk_coverage(self):
        data = _panel()
        data["volume"][-1, 100:] = 0
        result = ranking.evaluate(data)
        self.assertEqual(result["order"], [])
        self.assertGreater(len(result["signals"]), 0)
        self.assertLessEqual(len(result["signals"]), 100)
        self.assertNotIn(data["codes"][-1], result["signals"])

    def test_invalid_calendar_and_identity(self):
        data = _panel()
        with self.assertRaises(ValueError):
            ranking.evaluate(dict(data, dates=data["dates"][1:]))
        with self.assertRaises(ValueError):
            ranking.evaluate(dict(data, codes=data["codes"][::-1]))

    def test_minimum_commission_and_sale_tax(self):
        self.assertEqual(ranking._fees(1_000_000, "2026-01-05", False), 510)
        self.assertEqual(ranking._fees(1_000_000, "2026-01-05", True), 1_010)
        self.assertEqual(ranking._fees(2_000_000, "2026-01-05", False), 620)
        self.assertEqual(ranking._fees(1_000_000, "2022-04-28", True), 1_520)

    def test_third_to_fifth_marks_and_full_horizon_drawdown(self):
        dates = np.full(6, '2026-01-05')
        op = np.full((6, 3), 10.)
        close = op.copy()
        close[1] = 9.
        close[3:6, 0] = [10., 10.1, 10.2]
        valid = np.ones(close.shape, dtype=bool)
        valid[-1, 1] = False
        gap = np.zeros_like(close)
        gap[1, 2] = .10
        ok, y = ranking._targets(0, np.arange(3), valid, gap, dates, op, close)
        np.testing.assert_array_equal(ok, [True, False, False])
        self.assertAlmostEqual(y[0, 0], 2 / 3)
        self.assertAlmostEqual(y[0, 1], np.mean([998990, 1008985, 1018980]) / 1000510 - 1)
        self.assertEqual(y[0, 2], 1.)

    def test_stable_ties_and_decline_gates(self):
        ids = np.arange(160)
        pred = np.tile([.54, .012, .10], (len(ids), 1))
        peers = np.tile([.01, .00, .5], (len(ids), 1))
        market = np.array([-1, -.01, -.03, -.05, .35, .35])
        peers[0, 2] = .49
        peers[1, 1] = market[2]
        pred[2, 0] = .53
        pred[3, 2] = .161
        pred[4, 1] = .0019
        np.testing.assert_array_equal(ranking._order(ids, pred, peers, market), np.arange(5, 20))
        market[4] = .3499
        self.assertEqual(len(ranking._order(ids, pred, peers, market)), 0)
        market[0] = 0
        np.testing.assert_array_equal(ranking._order(ids, pred, peers, market)[:2], [0, 1])


if __name__ == "__main__":
    unittest.main()
