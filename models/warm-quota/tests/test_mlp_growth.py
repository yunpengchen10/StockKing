"""Exercise the live nomination path with synthetic prices and no external I/O."""
import copy
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_rotation as tape
from index_switch import mlp_growth as growth, quota_snapshot as quota
from index_switch.mlp_growth import inference
from watch import rotation


def fixture(n=8):
    codes = [str(600001+i) for i in range(440)]
    slate = codes[:n]
    day = "2026-12-16"
    days = np.busday_offset(np.datetime64(day), np.arange(-60, 1)).astype(str)
    panel = dict(codes=np.asarray(codes), dates=days, close=np.full((61,440), 10.),
                 volume=np.ones((61,440)), action=np.zeros((61,440),bool))
    snap = dict(codes=codes, order=slate[:15], sourceDigest="test", asof=day,
                stocks={c:dict(close=10., base={"ok":True}) for c in codes},
                conflicts={c:[] for c in slate[:15]},
                dynamic={"stocks":{c:dict(q=3) for c in codes}},
                correlation=dict(days=days.tolist(),paths={c:[10.]*61 for c in slate[:15]}))
    daily = dict(version=quota.MODEL, asof=day, warm=False, baseCount=n,
                 order=slate, route="base" if n else "empty", kind="")
    return panel, snap, daily


def attach(panel, snap, daily):
    x = ((np.arange(440*44).reshape(440,44)*37 % 211)-105).astype("f4")/64
    with patch("index_switch.quota_fit.build",return_value=daily), \
            patch("index_switch.compute._conflicts",return_value={c:[] for c in daily["order"]}), \
            patch("index_switch.mlp_growth.features.build",return_value=(np.arange(440),x)):
        quota.attach_quota(panel,snap,{})
    return quota.activate(snap)


class Integration(unittest.TestCase):
    def test_original_approvals_are_immutable_and_long_lists_survive(self):
        for n in (0,1,2,8,12,13,291):
            with self.subTest(n=n):
                p,s,q=fixture(n)
                original=copy.deepcopy(s)
                active=attach(p,s,q)
                self.assertEqual(original,{k:s[k] for k in original})
                self.assertEqual(s["warmQuota"]["order"],p["codes"][:n].tolist())
                self.assertCountEqual(active["order"],q["order"])
                g=s["mlpGrowth"]
                self.assertEqual(len(g["ranked"]),min(12,n) if n>1 else 0)
                self.assertEqual(active["order"][len(g["ranked"]):],
                                 [c for c in q["order"] if c not in g["ranked"]])
                self.assertEqual(quota.describe(active)["ranker"],growth.VERSION)

    def test_skip_current_action_and_reject_invalid_or_outdated_ranking(self):
        p,s,q=fixture()
        p["action"][-1,0]=True
        active=attach(p,s,q)
        self.assertNotIn(p["codes"][0],active["mlpGrowth"]["ranked"])
        for key,val in [("version","wrong"),("asof","2026-12-15"),("original",[]),
                        ("scores",[float("inf")]*7),("sourceDigest","other"),
                        ("ranked",s["mlpGrowth"]["ranked"][::-1]),("slate",["600088"]*7)]:
            with self.subTest(key=key):
                bad=copy.deepcopy(s)
                bad["mlpGrowth"][key]=val
                self.assertIsNone(quota.activate(bad))
        s.pop("mlpGrowth")
        self.assertIsNone(quota.activate(s))
        p["dates"][-1]="2026-12-17"
        with self.assertRaises(ValueError):
            growth.build(p,s)
        p["dates"][-1]=s["asof"]="2024-12-31"
        with self.assertRaises(ValueError):
            growth.build(p,s)

    def test_empty_and_single_fallback_do_not_create_candidates(self):
        p,s,q=fixture(0)
        q.update(order=["600001"],kind="group",route="fallback",warm=True)
        with patch.object(inference,"tail_scores",side_effect=AssertionError):
            view=attach(p,s,q)
        self.assertEqual(view["order"],q["order"])
        self.assertEqual(view["mlpGrowth"]["status"],"single")

    def test_intraday_uses_the_order_but_retains_the_gates(self):
        p,s,q=fixture(15)
        v=attach(p,s,q)
        obs,ctx=tape.inputs()
        ctx["selection"]=quota.describe(v)
        obs["order"]=v["order"]
        self.assertNotEqual(obs["order"][0],q["order"][0])
        raw=rotation.initial(tape.t,[])
        raw.update(close=s["asof"])
        items,_=rotation.decide(obs,ctx,raw)
        self.assertEqual([i["code"] for i in items],obs["order"][:1])
        self.assertIn(growth.LABEL,items[0]["why"])
        first,second=obs["order"][:2]
        obs["minutes"][first]["flow5"]=0
        self.assertEqual(tape.run(obs,ctx)[0],[second])
        ctx["seen"]=[second]
        self.assertEqual(tape.run(obs,ctx)[0],[])
        ctx["seen"]=[]
        ctx["allocation"]["room"]=0
        self.assertEqual(tape.run(obs,ctx)[0],[])

    def test_no_padding_or_phantom_candidates(self):
        x=np.random.default_rng(2).normal(size=(12,49)).astype("f4")
        whole=inference.growth_scores(x)
        for n in [2,5,8,11]:
            self.assertEqual(np.argsort(-whole[:n]).tolist(),
                             np.argsort(-inference.shortlist_scores(x[:n])).tolist())
        for n in [0,1,13]:
            with self.assertRaises(ValueError):
                inference.shortlist_scores(np.zeros((n,49)))


if __name__=="__main__":
    unittest.main()
