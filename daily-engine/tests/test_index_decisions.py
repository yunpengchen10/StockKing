"""Synthetic cases. No external access, accounts, secrets or user holdings."""
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from src.services.yao_scout.index_switch import compute, decisions
from src.services.yao_scout.index_switch.index_snapshot import current, select_route, shortlist, VERSION, TZ


class Decisions(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 3, 23, 10, tzinfo=TZ)
        self.code = "600001"
        self.stock = dict(close=10., peaks=[["2026-03-20", 10.]], base=None, lastAction=None,
                          hold=-.005, downRisk=.1)
        self.data = dict(version=VERSION, asof="2026-03-20", fitDate="2026-03-16",
                         exitFitDate="2026-03-19", route="defensive", five=-.015, twenty=.01,
                         cap=1, stocks={self.code: self.stock}, order=[self.code],
                         codes=[self.code, "600002"], conflicts={self.code: ["600002"]}, down=False)

    def test_either_threshold(self):
        self.assertEqual(select_route(-.015, .02), "defensive")
        self.assertEqual(select_route(.01, -.04), "defensive")
        self.assertEqual(select_route(-.014999, -.039999), "original")

    def test_date_and_integrity(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(current(self.now, tmp))
            compute.save(tmp, self.data)
            self.assertEqual(current(self.now, tmp), self.data)
            for i in (-3, -1, 1, 2):
                self.assertIsNone(current(self.now + timedelta(days=i), tmp))
            f = Path(tmp) / "latest.json"
            f.write_bytes(f.read_bytes().replace(b"defensive", b"original"))
            self.assertIsNone(current(self.now, tmp))
            compute.save(tmp, dict(self.data, fitDate="2026-03-21"))
            self.assertIsNone(current(self.now, tmp))

    def test_capacity_and_correlation(self):
        self.assertEqual(shortlist(self.data, set()), [self.code])
        for names in ([self.code], ["600002"], ["800001"], self.data["codes"] * 3):
            self.assertEqual(shortlist(self.data, names), [])
        self.assertFalse(decisions.candidate_rows(None, []))

    def test_hard_exit_first(self):
        for route in ("original", "defensive"):
            cfg = dict(self.data, route=route)
            self.assertIn("6%", decisions.reason(cfg, self.stock, .94, 1.))
            self.assertIn("5%", decisions.reason(cfg, self.stock, 1., 1.10))
            self.assertIn("五日", decisions.reason(cfg, dict(self.stock, base={"l":.23}), 1., 1.))

    def test_incremental_exit(self):
        self.assertFalse(decisions.reason(dict(self.data, route="original"), self.stock, 1., 1.))
        self.assertIn("继续", decisions.reason(self.data, self.stock, 1., 1.))
        self.stock.update(hold=-.002, downRisk=.20)
        self.assertIn("增量", decisions.reason(self.data, self.stock, 1., 1.))
        self.stock.update(hold=0.)
        self.assertFalse(decisions.reason(self.data, self.stock, 1., 1.))
        self.assertIn("增量", decisions.reason(self.data, self.stock, .99, 1.))
        self.stock.update(hold=.001, downRisk=.3)
        self.assertFalse(decisions.reason(self.data, self.stock, .99, 1.))

    def test_previous_lots_only(self):
        old = dict(date="2026-03-20", price=10., quantity=100)
        book = dict(lots=[old, dict(old, date="2026-03-23", price=20.)])
        row = dict(code=self.code, sellable=100)
        self.assertIn("继续", decisions.holding(self.data, book, row, 10.)["reason"])
        self.assertIsNone(decisions.holding(self.data, book, row, 9.))
        self.assertIsNone(decisions.holding(self.data, book, dict(row,sellable=0), 10.))


if __name__ == "__main__":
    unittest.main()
