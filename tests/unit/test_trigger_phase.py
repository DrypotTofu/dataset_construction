"""Offline shared-trigger phase search tests."""
from __future__ import annotations

import unittest

import numpy as np

from domain.alignment.trigger_phase import (
    actual_anchor_grid,
    match_camera_group,
    search_shared_trigger_phase,
)


class TriggerPhaseTests(unittest.TestCase):
    def test_anchor_grid_uses_unique_measured_frames(self):
        anchor = np.rint(np.arange(12) * (1e9 / 60)).astype(np.int64)
        others = [anchor.copy()]
        grid = actual_anchor_grid(anchor, others, 30.0)
        self.assertTrue(np.all(np.isin(grid, anchor)))
        self.assertEqual(len(np.unique(grid)), len(grid))
        self.assertGreater(len(grid), 2)

    def test_phase_recovers_exposure_start_offset(self):
        period = 1e9 / 30
        anchor = np.rint(np.arange(1, 121) * period).astype(np.int64)
        delay = 5_000_000
        result = search_shared_trigger_phase(
            anchor, {'wrist.arm_1': delay, 'wrist.arm_3': delay},
            coarse_step_ns=100_000, fine_step_ns=1_000)
        expected = round(period - delay)
        self.assertLessEqual(min(abs(result.phase_ns - expected),
                                 abs(result.phase_ns - round(period) - expected)), 1_000)
        self.assertLess(result.objective_mean_ns, 1_000)

    def test_joint_match_returns_reuse_aware_validity(self):
        anchor = np.asarray([100, 110], dtype=np.int64)
        other = np.asarray([100], dtype=np.int64)
        match = match_camera_group(anchor, {'wrist.arm_1': other}, joint=True)
        self.assertEqual(match.camera_valid.tolist(), [True, False])


if __name__ == '__main__':
    unittest.main()
