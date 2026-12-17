"""Synthetic close and intraday checks. No historical files, accounts or network."""
from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_rotation as tape
from index_switch.quota_fit import choose
from index_switch.quota_snapshot import describe
from watch import rotation


def section(n=440):
    """Create two tied leaders, both below the original win threshold."""
    def full(value):
        return np.full(n, value, dtype=float)

    p = dict(
        asof="2026-12-16", codes=np.asarray([str(600001 + i) for i in range(440)]),
        ix=np.arange(n), win=full(.48), edge=full(-.01), loss=full(.15),
        peer=np.zeros((n, 3)), market=[0, 0, 0, 0, .5, .5],
        valid=np.ones(440, bool), down=np.full(440, .1), safety=np.zeros(440, bool),
        nl=full(0), up=.50, old=.49, volup=.50, tails=.04999,
        c=full(11), op=full(10), prev=full(10), prior_high=full(10.99),
        v20=full(1.3), has_action=np.zeros(n, bool), action=np.zeros(n, bool),
        location=full(.59), pressure=full(0), flow=full(0),
    )
    for key in ("nl", "pressure", "flow"):
        p[key][7:9] = .8
    p["peer"][7:9] = [.01, 0, .65]
    p["edge"][7:9] = .01
    return p


class DailyTests(unittest.TestCase):
    def test_one_breakout_even_with_tie(self):
        result = choose(**section())
        self.assertEqual(result["route"], "fallback")
        self.assertEqual(result["kind"], "breakout")
        self.assertEqual(result["evidence"]["alternatives"], 2)
        self.assertEqual(result["order"], ["600008"])

    def test_warm_and_coverage_boundaries(self):
        for key, value in [("up", .4999), ("volup", .4999), ("tails", .05)]:
            with self.subTest(key=key):
                p = section()
                p[key] = value
                result = choose(**p)
                self.assertFalse(result["warm"])
                self.assertEqual(result["order"], [])
        self.assertEqual(choose(**section(149))["route"], "empty")
        self.assertEqual(choose(**section(150))["route"], "fallback")
        p = section()
        p.update(old=.35, up=.55, volup=.55)
        self.assertTrue(choose(**p)["recovery"])

    def test_risk_and_action_filters(self):
        for key, value in [
            ("safety", True), ("valid", False), ("down", .25), ("action", True),
            ("has_action", True), ("loss", .1901), ("v20", 1.299),
            ("prior_high", 11), ("prev", 11), ("op", 11),
        ]:
            with self.subTest(key=key):
                p = section()
                p[key][7:9] = value
                self.assertEqual(choose(**p)["route"], "empty")

    def test_group_threshold_and_base_priority(self):
        p = section()
        p["v20"][:] = 1.
        p["location"][:] = .6
        self.assertEqual(choose(**p)["kind"], "group")
        p["location"][:] = .5999
        self.assertEqual(choose(**p)["order"], [])
        p["v20"][:] = 1.4
        p["win"][38], p["edge"][38] = .6, .02
        result = choose(**p)
        self.assertEqual(result["route"], "base")
        self.assertEqual(result["order"], ["600039"])

    def test_no_early_cutoff_even_when_cold(self):
        p = section()
        p["win"][:300], p["edge"][:300] = .60, .012
        p["valid"][1] = False
        p["up"] = .20
        result = choose(**p)
        self.assertFalse(result["warm"])
        self.assertEqual(result["baseCount"], 299)
        self.assertEqual(result["order"], [str(600001 + i) for i in range(300) if i != 1])

    def test_defensive_peer_gate(self):
        p = section()
        p["market"][0], p["up"] = -1, 0
        p["win"][7], p["edge"][7], p["peer"][7, 1] = .535, .011, .001
        self.assertEqual(choose(**p)["order"], ["600008"])
        p["peer"][7, 1] = 0
        self.assertEqual(choose(**p)["order"], [])


def review(p, *, held=(), seen=()):
    """Pass the actual daily selection into the actual portfolio decision."""
    result = choose(**p)
    order = result["order"]
    obs, defaults = tape.inputs()
    industries = {c: "group-" + c for c in order}
    obs.update(
        order=order, industries=industries, close=dict.fromkeys(order, 10.),
        groups={i: tape.sample[:25] for i in industries.values()},
        quotes={c: tape.quote(c) for c in order + tape.sample},
        minutes={c: tape.bars() for c in order},
        final={c: tape.quote(c) for c in order},
    )
    book = dict(positions=dict.fromkeys(held), foreign=False, referenceCapital=100000)
    snap = dict(
        cap=2, codes=p["codes"], warmQuota=result, conflicts={c: [] for c in order},
        dynamic={"stocks": {c: {"q": 3} for c in order}},
    )
    ctx = rotation.context(book, snap, {}, order, defaults["allocation"], seen)
    ctx["selection"] = describe(snap)
    return obs, ctx


class IntradayTests(unittest.TestCase):
    def test_fallback_checks_holdings_and_previous_notices_separately(self):
        code = "600008"
        passed, info = tape.run(*review(section()))
        self.assertEqual(passed, [code])
        self.assertEqual(info["cap"], 1)
        for held, seen in [([code], []), ([], [code])]:
            with self.subTest(held=held, seen=seen):
                passed, info = tape.run(*review(section(), held=held, seen=seen))
                self.assertEqual(passed, [])
                self.assertEqual((info["heldCount"], info["used"]), (len(held), len(seen)))

    def test_empty_and_failed_fallback_stay_empty(self):
        p = section()
        p["up"] = .4
        out, info = tape.run(*review(p))
        self.assertEqual((out, info["candidates"]), ([], 0))
        obs, ctx = review(section())
        obs["minutes"]["600008"]["flow5"] = 0
        self.assertEqual(tape.run(obs, ctx)[0], [])

    def test_rank_41_can_pass_and_intraday_failure_never_replaces_originals(self):
        p = section()
        p["win"][100:141], p["edge"][100:141] = .60, .012
        obs, ctx = review(p)
        for c in obs["order"][:-1]:
            obs["quotes"][c]["price"] = 10.
        out, info = tape.run(obs, ctx)
        self.assertEqual((out, info["checked"]), (["600141"], 41))
        obs["quotes"]["600141"]["price"] = 10.
        out, info = tape.run(obs, ctx)
        self.assertEqual((out, info["selection"]["route"]), ([], "base"))


if __name__ == "__main__":
    unittest.main()
