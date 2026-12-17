"""Offline checks against the frozen PyTorch networks using artificial features only."""

import unittest
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "monitor"))
from index_switch.mlp_growth import inference


class GrowthInferenceTests(unittest.TestCase):
    def test_two_stage_reference_and_order(self):
        # Golden scores come from the two tail networks and three original MLP seeds.
        x = ((np.arange(12 * 44).reshape(12, 44) * 37 % 211) - 105).astype("f4") / 64
        tail = inference.tail_scores(x)
        np.testing.assert_allclose(
            tail[[0, 5, 11]],
            [[0.11162311, 0.24989551, 0.19664924, 0.05088983, 0.07784326],
             [0.01256504, 0.14732783, 0.07220695, 0.05416654, 0.06115766],
             [0.00109957, 0.02056809, 0.07552912, 0.05053940, 0.04876655]],
            rtol=0, atol=1e-6,
        )
        slate = np.column_stack((x, tail))
        score = inference.growth_scores(slate)
        np.testing.assert_allclose(
            score,
            [-0.33542237, 0.11514942, 0.24532491, -0.20933948, 0.02125423, 0.62600730,
             -0.41347080, -0.34369525, 0.29370087, 0.19857933, -0.20741938, 0.00933085],
            rtol=0, atol=3e-6,
        )
        self.assertEqual(np.argsort(-score).tolist(), [5, 8, 2, 9, 1, 4, 11, 10, 3, 0, 7, 6])
        np.testing.assert_allclose(inference.growth_scores(slate[::-1]), score[::-1], atol=3e-6)

    def test_invalid_slate_is_rejected(self):
        for shape in ((11, 49), (13, 49), (12, 44), (49,)):
            with self.subTest(shape=shape), self.assertRaises(ValueError):
                inference.growth_scores(np.zeros(shape))
        with self.assertRaises(ValueError):
            inference.tail_scores(np.full((100, 44), np.nan))
        with self.assertRaises(ValueError):
            inference.growth_scores(np.full((12, 49), np.inf))

    def test_corruption_is_rejected_before_loading(self):
        inference._parameters.cache_clear()
        with patch.object(inference, "_WEIGHTS") as weights, patch.object(np, "load") as reader:
            weights.read_bytes.return_value = b"damaged"
            with self.assertRaisesRegex(ValueError, "checksum"):
                inference.tail_scores(np.zeros((1, 44)))
            reader.assert_not_called()
