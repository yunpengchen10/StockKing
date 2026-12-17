"""Frozen MLP + Log Growth 2026 two-stage scorer. No training or price access."""

from functools import lru_cache
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import numpy as np


_WEIGHTS = Path(__file__).with_name("mlp_log_2026.npz")
_WEIGHTS_SHA256 = "a0bc1eaf72287782248655a37ff7d08f558bd295e04d18a95164b1ba424445e4"


@lru_cache(maxsize=1)
def _parameters():
    """Read the shipped tensors only, verifying the same bytes used for inference."""
    payload = _WEIGHTS.read_bytes()
    if sha256(payload).hexdigest() != _WEIGHTS_SHA256:
        raise ValueError("MLP Log Growth 2026 weight checksum mismatch")
    with np.load(BytesIO(payload), allow_pickle=False) as archive:
        params = {key: archive[key] for key in archive.files}
    for a in params.values():
        a.flags.writeable = False
    return params


def _features(values, width, rows=None):
    x = np.asarray(values, dtype=np.float32)
    if x.ndim != 2 or x.shape[1] != width or (rows is not None and x.shape[0] != rows):
        raise ValueError(f"Expected features with shape ({rows or 'N'}, {width})")
    if not np.isfinite(x).all():
        raise ValueError("MLP features must be finite")
    return x


def _hidden(x, params, layer):
    """Affine layer followed by SiLU; dropout is disabled at inference."""
    z = x @ params[layer + ".weight"].T + params[layer + ".bias"]
    return z / (1.0 + np.exp(-z))


def _tail_model(x, params, prefix):
    a = _hidden(x, params, prefix + ".shared.0")
    a = _hidden(a, params, prefix + ".shared.3")
    heads = []
    for head in (".events", ".cont"):
        layer = prefix + head
        b = _hidden(a, params, layer + ".0")
        heads.append(b @ params[layer + ".2.weight"].T + params[layer + ".2.bias"])
    return np.column_stack(heads)


def tail_scores(x44):
    """Return p20, p10, loss probability, mean return and tail rank score per row."""
    x = _features(x44, 44)
    p = _parameters()
    y = (_tail_model(x, p, "tail0") + _tail_model(x, p, "tail1")) / 2.0
    # Correct the class weights before applying held-out logit calibration.
    c = p["calibration"]
    logits = (y[:, :4] - np.log([1.0, 1.0, 2.0, 4.0])) * c[0] + c[1:]
    prob = np.exp(logits - logits.max(axis=1, keepdims=True))
    prob /= prob.sum(axis=1, keepdims=True)
    loss = prob[:, 0]
    p20 = prob[:, 3]
    p10 = p20 + prob[:, 2]
    mu = y[:, 4] * np.float32(0.075)
    downside = np.maximum(y[:, 5] * np.float32(0.045), 0.0)
    score = mu + 0.20 * p20 + 0.05 * p10 - 0.04 * loss - 0.25 * downside
    return np.column_stack((p20, p10, loss, mu, score)).astype(np.float32)


def growth_scores(x49):
    """Score one complete top-12 slate. Higher scores rank first; these are not probabilities."""
    x = _features(x49, 49, rows=12)
    return shortlist_scores(x)


def shortlist_scores(x49):
    """A smaller admitted slate has the same pointwise network and no padding."""
    x = _features(x49, 49)
    if not 2 <= len(x) <= 12:
        raise ValueError("Expected two to twelve nominated stocks")
    p = _parameters()
    x = np.clip((x - p["avg"]) / p["scale"], -6.0, 6.0)
    scores = []
    for prefix in ("mlp0", "mlp1", "mlp2"):
        a = _hidden(x, p, prefix + ".embed.0")
        a = _hidden(a, p, prefix + ".embed.3")
        a = _hidden(a, p, prefix + ".head.0")
        scores.append(a @ p[prefix + ".head.2.weight"][0])
    # The original ensemble averages raw logits before normalising within the slate.
    z = np.mean(scores, axis=0)
    return 0.30 * (z - z.mean()) / max(z.std(), np.float32(0.05))
