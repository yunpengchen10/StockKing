"""Compute a single Stock King daily selection in memory, without live services."""
import argparse
from datetime import date
import json
import os
from pathlib import Path
import sys
from zipfile import BadZipFile

for key in ("OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ[key] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent / "monitor"))

import numpy as np
from index_switch import compute, dynamic_fit, features, feeds, quota_snapshot
from index_switch import registered_close, registered_overlay


def synthetic_panel():
    """Artificial weekdays and symbols. No exchange calendar or real prices."""
    rng = np.random.default_rng(440)
    days = np.arange("2020-01-02", "2023-02-01", dtype="datetime64[D]")
    dates = days[np.is_busday(days)].astype("U10")
    codes = np.array([f"600{i:03d}" for i in range(440)])
    shape = (len(dates), len(codes))
    market = rng.normal(.0002, .009, size=(len(dates), 1))
    group = rng.normal(0, .009, size=(len(dates), 22))
    moves = market + group[:, np.arange(440) % 22] + rng.normal(0, .017, shape)
    close = np.round(20 * np.cumprod(1 + moves.clip(-.08, .08), axis=0), 2)
    previous = np.vstack((np.full((1, 440), 20.), close[:-1]))
    opening = np.round(previous * (1 + rng.normal(0, .005, shape)), 2)
    spread = rng.uniform(.001, .015, shape)

    def index(start):
        levels = start * np.cumprod(1 + market[:, 0] + rng.normal(0, .002, len(dates)))
        return np.column_stack((np.r_[start, levels[:-1]], levels))

    return dict(
        dates=dates, codes=codes, open=opening, close=close,
        high=np.round(np.maximum(opening, close) * (1 + spread), 2),
        low=np.round(np.minimum(opening, close) * (1 - spread), 2),
        volume=np.rint(rng.lognormal(14, .6, shape)), cash=np.zeros(shape),
        shares=np.ones(shape), action=np.zeros(shape, bool),
        csi300=index(4000.), shanghai=index(3000.),
    )


def read_history(path):
    if path.suffix.lower() != ".npz" or not path.is_file():
        raise ValueError("Expected a local .npz history file")
    keys = {"dates", "codes", *feeds._FIELDS, *feeds._INDEX}
    with np.load(path, allow_pickle=False) as data:
        if sorted(data.files) != sorted(keys):
            raise ValueError("Expected exactly these arrays: " + ", ".join(sorted(keys)))
        return {key: data[key] for key in keys}


def truncate(panel, asof):
    for key, arr in panel.items():
        kinds = "U" if key in ("dates", "codes") else "b" if key == "action" else "iuf"
        if not isinstance(arr, np.ndarray) or arr.dtype.kind not in kinds:
            raise ValueError(f"Invalid dtype for {key}")
    feeds._validate(panel)
    dates, codes = panel["dates"], panel["codes"]
    if len(codes) != 440 or np.any(codes[1:] <= codes[:-1]):
        raise ValueError("Expected 440 distinct, ascending stock codes")
    if any(date.fromisoformat(d).isoformat() != d for d in dates):
        raise ValueError("Dates must use YYYY-MM-DD")
    target = dates[-1] if asof is None else asof
    if target not in dates:
        raise ValueError("Requested --asof must match an exact session in the panel")
    end = int(np.searchsorted(dates, target)) + 1
    if dates[0] != "2020-01-02" or dynamic_fit.START not in dates[:end]:
        raise ValueError("Need history from 2020-01-02 through at least 2022-12-30")
    # All prices, indices and corporate action data stop before the first model fit.
    return {k: a if k == "codes" else a[:end] for k, a in panel.items()}


def calculate(panel, demo):
    snap = compute.build(panel)
    snap["sourceDigest"] = registered_close.digest(snap)
    model = features.build(panel["dates"], panel["codes"], panel)
    snap["dynamic"] = dynamic_fit.evaluate(panel, snap, model)
    registered_overlay.attach(panel, snap)
    quota_snapshot.attach_quota(panel, snap, model)
    active = quota_snapshot.activate(snap)
    if active is None:
        raise ValueError("Selection did not pass snapshot validation")
    daily = active["warmQuota"]
    result = dict(
        source="synthetic-demo" if demo else "history", model=daily["version"],
        asof=active["asof"], sessions=len(panel["dates"]), pool=len(active["codes"]),
        fitDate=daily["fitDate"], entryFitDate=daily["entryFitDate"],
        exitFitDate=active["exitFitDate"], route=daily["route"], warm=daily["warm"],
        kind=daily["kind"], baseCount=daily["baseCount"], candidates=len(active["order"]),
    )
    if not demo:
        result["order"] = active["order"]
        if "mlpGrowth" in active:
            result["ranking"] = quota_snapshot.describe(active)
            result["originalOrder"] = daily["order"]
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo", action="store_true", help="Use deterministic artificial market data")
    mode.add_argument("--history", type=Path, metavar="PATH", help="Use a local history.npz panel")
    parser.add_argument("--asof", metavar="YYYY-MM-DD", help="Include only sessions through this close")
    args = parser.parse_args()
    try:
        panel = synthetic_panel() if args.demo else read_history(args.history)
        result = calculate(truncate(panel, args.asof), args.demo)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    except (ValueError, TypeError, OSError, BadZipFile, EOFError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
