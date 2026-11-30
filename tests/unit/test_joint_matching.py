"""Joint nearest-frame selection around a fixed camera anchor."""
from __future__ import annotations

import unittest

import numpy as np

from domain.alignment.matching import joint_nearest_indices, nearest_index


class JointMatchingTests(unittest.TestCase):
    def test_minimizes_group_spread_instead_of_independent_errors(self):
        timestamps = {
            'endoscope.left': np.asarray([100], dtype=np.int64),
            'wrist.arm_1': np.asarray([90, 104], dtype=np.int64),
            'wrist.arm_3': np.asarray([99, 103], dtype=np.int64),
        }
        independent = {
            sid: nearest_index(ts, 100)[0]
            for sid, ts in timestamps.items() if sid != 'endoscope.left'
        }
        self.assertEqual(independent, {'wrist.arm_1': 1, 'wrist.arm_3': 0})

        selected, spread = joint_nearest_indices(
            timestamps, 'endoscope.left', 0,
            ('wrist.arm_1', 'wrist.arm_3'))

        self.assertEqual(selected, {
            'endoscope.left': 0,
            'wrist.arm_1': 1,
            'wrist.arm_3': 1,
        })
        self.assertEqual(spread, 4)
        independent_times = [100, 104, 99]
        self.assertEqual(max(independent_times) - min(independent_times), 5)

    def test_anchor_is_fixed_and_ties_are_deterministic(self):
        timestamps = {
            'endoscope.left': np.asarray([100, 200], dtype=np.int64),
            'wrist.arm_1': np.asarray([198, 202], dtype=np.int64),
        }
        selected, spread = joint_nearest_indices(
            timestamps, 'endoscope.left', 1, ('wrist.arm_1',))
        self.assertEqual(selected, {'endoscope.left': 1, 'wrist.arm_1': 0})
        self.assertEqual(spread, 2)


if __name__ == '__main__':
    unittest.main()
