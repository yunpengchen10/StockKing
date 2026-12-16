"""Offline unit tests. No requests to market providers."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from src.services.yao_scout.index_switch import feeds


class TestFeeds(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.path = self.directory / "history.npz"
        self.days = ["2025-01-02", "2025-01-03"]
        seed = {k: np.full((1, 2), 10.) for k in feeds._BARS}
        index = {k: np.array([[100., 103.]]) for k in feeds._INDEX}
        np.savez(self.path, dates=[self.days[0]], codes=["600000","600001"], action=[[False]*2],
                 cash=[[0.]*2], shares=[[1.]*2], **seed, **index)
        self.pristine = self.path.read_bytes()
        self.quotes = [[self.days[0], 10, 10, 10, 10, 10], [self.days[1], 10, 11, 11, 9, 15]]
        self.indexes = {k: {day: (100., 103.) for day in self.days} for k in feeds._INDEX.values()}

    def fake(self, url, params):
        if url == feeds._CSI:
            code = params["indexCode"]
            data = [dict(indexCode=code, tradeDate=day.replace("-", ""), open=op, close=cl,
                         high=105, low=99) for day, (op, cl) in self.indexes[code].items()]
            return dict(success=True, data=data)
        if url == feeds._EM:
            return dict(code=9201, result=None)
        if url == feeds._QQ:
            self.assertTrue(params["param"].endswith(","))
            if params["param"].startswith("sh600001,"):
                rows = [[day, 10, 10, 10, 10, 10] for day in self.days]
                return dict(code=0, data={"sh600001": dict(day=rows, qt={"sh600001": ["", "", "600001"]})})
            return dict(code=0, data={"sh600000": dict(day=self.quotes, qt={"sh600000": ["", "", "600000"]})})
        if url == feeds._SINA:
            return getattr(self, "sina", [])
        raise AssertionError(url)

    def run_update(self):
        with patch.object(feeds, "_get", self.fake), patch.object(feeds, "_snapshots", return_value={}):
            self.assertEqual(feeds.refresh(self.directory, self.days[1]), self.path)

    def check_rejection(self):
        with self.assertRaises(ValueError):
            self.run_update()
        self.assertEqual(self.path.read_bytes(), self.pristine)

    def test_units_and_cache(self):
        self.run_update()
        with np.load(self.path, allow_pickle=False) as archive:
            self.assertEqual(archive["dates"].tolist(), self.days)
            self.assertEqual(archive["volume"][-1, 0], 1500)
            self.assertEqual(archive["close"][-1, 0], 11.)
            self.assertFalse(archive["action"][-1, 0])
        with patch.object(feeds, "_get", side_effect=AssertionError):
            self.assertEqual(feeds.refresh(self.directory, self.days[-1]), self.path)

    def test_missing_quote_is_not_a_halt(self):
        self.quotes.pop()
        self.check_rejection()
        self.sina = [{"day": self.days[1], "volume": 0}]
        self.run_update()
        with np.load(self.path, allow_pickle=False) as archive:
            self.assertTrue(np.isnan(archive["close"][-1, 0]))
            self.assertFalse(archive["volume"][-1, 0] > 0)

    def test_overlap(self):
        self.quotes[0][2] = 9.5
        self.quotes[0][4] = 9
        self.check_rejection()

    def test_divergent_indexes(self):
        self.indexes["000001"].pop(self.days[1])
        self.check_rejection()

    def test_changed_index(self):
        self.indexes["000300"][self.days[0]] = (100, 104)
        self.check_rejection()

    def test_ex_date(self):
        self.quotes[-1].append(dict(cqr=self.days[1], FHcontent="10送2股转增1股派0.25元", fh_sh=".25"))
        self.run_update()
        with np.load(self.path, allow_pickle=False) as archive:
            self.assertEqual(archive["cash"][-1, 0], .025)
            self.assertEqual(archive["shares"][-1, 0], 1.3)
            self.assertTrue(archive["action"][-1, 0])

    def test_unknown_action(self):
        self.quotes[-1].append(dict(cqr=self.days[1], FHcontent="10配3股"))
        self.run_update()
        with np.load(self.path, allow_pickle=False) as archive:
            self.assertTrue(archive["action"][-1, 0])
            self.assertTrue(np.isnan(archive["cash"][-1, 0]))

    def test_snapshot_validation(self):
        def line(code, timestamp):
            fields = [""] * 35
            fields[2:7] = [code, "11", "10", "10", "32"]
            fields[30] = timestamp
            fields[33:35] = ["11", "9"]
            return f'v_sh{code}="{"~".join(fields)}";'

        with patch.object(feeds.requests, "Session") as session:
            response = session.return_value.__enter__.return_value.get.return_value.__enter__.return_value
            response.status_code = 200
            response.content = "".join([line("600000", "20250103153001"),
                                        line("600001", "20250103145959"),
                                        line("600002", "20250102160000")]).encode()
            quotes = feeds._snapshots(["600000", "600001", "600002"], self.days[1])
        self.assertEqual(quotes, {"600000": ((10., 11., 11., 9., 3200.), 10.)})

    def test_bulk_overlapping_prices(self):
        snapshot = ((10., 11., 11., 9., 12300.), 10.)
        with patch.object(feeds, "_get", self.fake), patch.object(
                feeds, "_snapshots", return_value={"600000": snapshot, "600001": snapshot}), patch.object(
                feeds, "_stock", side_effect=AssertionError):
            feeds.refresh(self.directory, self.days[1])
        with np.load(self.path, allow_pickle=False) as history:
            self.assertEqual(history["volume"][-1, 0], 12300.)

    def test_daily_fallback_units_and_sessions(self):
        def fallback(url, params):
            if url == feeds._QQ:
                raise PermissionError
            if url == feeds._SINA:
                return [dict(day=day, open=10, close=10, high=12, low=9, volume=12345)
                        for day in self.days]
            return self.fake(url, params)

        with patch.object(feeds, "_get", fallback), patch.object(feeds, "_snapshots", return_value={}):
            feeds.refresh(self.directory, self.days[1])
        with np.load(self.path, allow_pickle=False) as history:
            self.assertEqual(history["volume"][-1, 0], 12345.)

    def test_no_publish_on_failure(self):
        with patch.object(feeds.os, "replace", side_effect=OSError):
            with self.assertRaises(OSError):
                self.run_update()
        self.assertEqual(self.path.read_bytes(), self.pristine)
        self.assertEqual(list(self.directory.iterdir()), [self.path])


if __name__ == "__main__":
    unittest.main()
