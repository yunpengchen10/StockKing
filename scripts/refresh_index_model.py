"""Build a Stock King close snapshot from the owner's local data. No order or notification APIs."""
import argparse
from datetime import datetime
import os
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE / 'daily-engine/src/services/yao_scout'))
from index_switch import compute, index_snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--folder', type=Path, help='Folder containing history.npz')
    parser.add_argument('--refresh', action='store_true', help='Fetch missing public bars through today after the close')
    args = parser.parse_args()
    folder = args.folder or index_snapshot.root() / 'index-switch-v1'
    for key in ('OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'OMP_NUM_THREADS', 'NUMEXPR_NUM_THREADS'):
        os.environ[key] = '2'
    now = datetime.now(index_snapshot.TZ)
    if args.refresh:
        print(compute.refresh_close(folder, now))
        return
    import numpy as np
    from index_switch.feeds import _validate
    with np.load(folder / 'history.npz', allow_pickle=False) as z:
        data = dict(z)
    _validate(data)
    asof = str(data['dates'][-1])
    if asof > now.date().isoformat() or (asof == now.date().isoformat() and now.hour < 15):
        raise ValueError('Incomplete trading day')
    path = folder / 'latest.json'
    if path.exists():
        import json
        old = json.loads(json.loads(path.read_bytes())['payload'])
        if old['asof'] > asof:
            raise ValueError('Cannot overwrite a newer snapshot')
    snapshot = compute.build(data)
    compute.save(folder, snapshot)
    print({key: snapshot[key] for key in ('asof', 'fitDate', 'exitFitDate', 'route', 'cap')})


if __name__ == '__main__':
    main()
