"""Close-only MLP + Log Growth ranking. Intraday validation needs no model runtime."""
from datetime import date
import math

VERSION = "mlp-log-growth-2026-v1"
FIRST = "2025-12-31"  # first signal for the frozen 2026 weights
LABEL = "MLP + Log Growth"


def build(panel, snapshot):
    """Only names already admitted by warm-quota can move up in priority."""
    asof = snapshot["asof"]
    if (date.fromisoformat(asof).isoformat() != asof or asof < FIRST
            or panel["dates"][-1] != asof or panel["codes"].tolist() != snapshot["codes"]):
        raise ValueError("Unaligned MLP inputs")
    base = snapshot["warmQuota"]["order"]
    result = dict(version=VERSION, asof=asof, sourceDigest=snapshot["sourceDigest"],
                  original=list(base), ranked=[], slate=[], scores=[])
    if len(base) < 2:
        return dict(result, status="single" if base else "empty")

    import numpy as np
    from .features import build as features
    from .inference import tail_scores, shortlist_scores

    ids, x = features(panel)
    tail = tail_scores(x)
    if not np.isfinite(tail).all():
        raise ValueError("Non-finite first-stage scores")
    allowed = set(base)
    codes = panel["codes"][ids]
    pool = [k for k in np.lexsort((codes, -tail[:, 4]))
            if codes[k] in allowed and not panel["action"][-1, ids[k]]][:12]
    if len(pool) < 2:
        return dict(result, status="insufficient")
    slate = codes[pool].tolist()
    scores = shortlist_scores(np.column_stack((x[pool], tail[pool])))
    order = np.argsort(-scores, kind="stable")
    return dict(result, status="applied", slate=slate, scores=scores.tolist(),
                ranked=[slate[j] for j in order])


def priority(snap):
    """Validate the stored record against the original admission list before using it."""
    base = snap["warmQuota"]["order"]
    g = snap["mlpGrowth"]
    if (g["version"] != VERSION or g["asof"] != snap["asof"] or g["asof"] < FIRST
            or g["sourceDigest"] != snap["sourceDigest"] or g["original"] != base):
        raise ValueError("MLP close mismatch")
    ranked, slate, scores = g["ranked"], g["slate"], g["scores"]
    if not all(isinstance(v, list) for v in (ranked, slate, scores)):
        raise ValueError("Invalid slate format")
    if g["status"] != "applied":
        expected = "empty" if not base else "single" if len(base) == 1 else "insufficient"
        if g["status"] != expected or ranked or scores or slate:
            raise ValueError("Inconsistent MLP skip")
        return list(base)
    if (not 2 <= len(slate) <= 12 or len(slate) != len(set(slate))
            or not set(slate).issubset(base) or len(slate) != len(scores)
            or not all(type(s) in (int, float) and math.isfinite(s) for s in scores)
            or ranked != [slate[i] for i in sorted(range(len(slate)), key=lambda i: -scores[i])]):
        raise ValueError("Invalid MLP ranking")
    return ranked + [c for c in base if c not in ranked]
