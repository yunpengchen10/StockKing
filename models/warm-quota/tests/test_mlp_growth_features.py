"""Synthetic tests only. Run with the monitor directory on PYTHONPATH."""
import unittest
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "monitor"))
from index_switch.mlp_growth import features


def sample():
    n, t = 165, 111
    rng = np.random.default_rng(20261217)
    cl = 12. * np.cumprod(1 + rng.uniform(-.03, .03, (t, n)), axis=0)
    op = cl * (1 + rng.uniform(-.005, .005, cl.shape))
    return dict(
        dates=pd.bdate_range("2020-01-02", periods=t).strftime("%Y-%m-%d").to_numpy(dtype=str),
        codes=np.asarray([f"{i:06d}" for i in range(1, n + 1)]),
        open=op, close=cl, high=cl * 1.01, low=cl * .99,
        volume=rng.uniform(1.e5, 1.e6, cl.shape),
        cash=np.zeros_like(cl), shares=np.ones_like(cl), action=np.zeros_like(cl, dtype=bool),
    )


class MlpFeaturesTest(unittest.TestCase):
    def test_columns_and_context(self):
        p = sample()
        ids, x = features.build(p)
        np.testing.assert_array_equal(ids, np.arange(165))
        self.assertEqual(x.shape, (165, 44))
        self.assertEqual(x.dtype, np.float32)
        self.assertTrue(np.isfinite(x).all() and np.max(np.abs(x)) <= 3)
        r = p["close"][-20:] / p["close"][-21:-1] - 1
        order = np.argsort(np.argsort(r[-1]))
        np.testing.assert_allclose(x[:, 0], (2 * order + 1) / 165 - 1, atol=1.e-7)
        up = (r > 0).mean(axis=1)
        context = [r[-1].mean() * 50, r[-5:].mean(axis=1).sum() * 25,
                   r.mean(axis=1).sum() * 12, (up[-1] - .5) * 2,
                   (up[-5:].mean() - .5) * 4]
        np.testing.assert_allclose(x[:, 25:30], np.broadcast_to(context, (165, 5)), atol=1.e-6)
        np.testing.assert_allclose(x[:, 30:38], x[:, [0, 2, 4, 8, 11, 13, 16, 18]] ** 2)
        np.testing.assert_allclose(x[:, 38:], x[:, [0, 2, 4, 11, 13, 18]] * x[:, 28:29])

    def test_frozen_peer_window(self):
        p = sample()
        # 909 + 110 = 1019. The latest graph was fitted at offset 91,
        # with returns from offsets 31..90, never 91..110.
        with patch.object(features.peer, "form", wraps=features.peer.form) as form:
            features.build(p)
        used, = form.call_args.args
        np.testing.assert_allclose(used, p["close"][31:91] / p["close"][30:90] - 1)

    def test_cash_split_and_unknown_terms(self):
        p = sample()
        p["action"][-1, :2] = True
        p["cash"][-1, :2] = [1., np.nan]
        p["shares"][-1, 0] = 2.
        ref = (p["close"][-2, 0] - 1.) / 2.
        for k, mult in {"open": 1., "high": 1.02, "low": .99, "close": 1.01}.items():
            p[k][-1, 0] = ref * mult
        p["close"][-2, 2] = np.nan
        p["high"][-1, 3] = p["close"][-2, 3] * 1.12
        p["volume"][-1, 4] = 0.
        r, gap, *_ = features._observations(p)
        self.assertAlmostEqual(r[-1, 0], .01)
        self.assertAlmostEqual(gap[0], 0.)
        ids, _ = features.build(p)
        self.assertIn(0, ids)
        self.assertFalse(set(range(1, 5)).intersection(ids))

    def test_incomplete_inputs(self):
        for key in ("dates", "codes", "volume", "action"):
            p = sample()
            if key == "dates":
                p[key][0] = "2019-12-31"
            elif key == "codes":
                p[key][1] = p[key][0]
            elif key == "action":
                p[key] = p[key][1:]
            else:
                p[key][-1, :20] = np.nan
            with self.subTest(field=key), self.assertRaises(ValueError):
                features.build(p)


if __name__ == "__main__":
    unittest.main()
