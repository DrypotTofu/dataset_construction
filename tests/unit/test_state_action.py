"""P4 state/action and episode validation unit tests."""
from __future__ import annotations

import math
import unittest

import numpy as np

from domain.episode_ir import EpisodeIR, SampleIR, SignalSpec
from domain.state_action import (
    ACTION_NAMES,
    STATE_NAMES,
    active_mask,
    jaw_normalised,
    relative_rot_6d,
    row_action,
    row_state,
)
from application.episode.validator import validate_episode
from domain.episode import EpisodeSpec


def _row(i: int, angle: float = 0.0) -> dict:
    row = {}
    for arm in (1, 2, 3, 4):
        prefix = f'arm{arm}_'
        row[prefix + 'position_x'] = float(arm) + i * 0.1
        row[prefix + 'position_y'] = float(arm)
        row[prefix + 'position_z'] = float(arm)
        row[prefix + 'scope_position_x'] = i * 0.2
        row[prefix + 'scope_position_y'] = 0.0
        row[prefix + 'scope_position_z'] = 0.0
        row[prefix + 'orientation_w'] = math.cos(angle / 2)
        row[prefix + 'orientation_x'] = 0.0
        row[prefix + 'orientation_y'] = 0.0
        row[prefix + 'orientation_z'] = math.sin(angle / 2)
        row[prefix + 'gripper_angle'] = 10.0 + arm
    return row


class StateActionTests(unittest.TestCase):
    def test_state_dimensions(self):
        state = row_state(_row(0))
        self.assertEqual(len(state), 32)
        self.assertEqual(len(STATE_NAMES), 32)

    def test_action_dimensions_and_jaw(self):
        action = row_action(_row(0), _row(1))
        self.assertEqual(len(action), 40)
        self.assertEqual(len(ACTION_NAMES), 40)
        for arm in range(4):
            self.assertAlmostEqual(action[arm * 10], 0.2, places=5)
            self.assertGreaterEqual(action[arm * 10 + 9], 0.0)
            self.assertLessEqual(action[arm * 10 + 9], 1.0)
        self.assertEqual(jaw_normalised(-1000.0), 0.0)
        self.assertEqual(jaw_normalised(1000.0), 1.0)

    def test_relative_rotation_known(self):
        q0 = [1.0, 0.0, 0.0, 0.0]
        s = math.sqrt(0.5)
        q1 = [s, 0.0, 0.0, s]          # +90 deg about z
        six = relative_rot_6d(q0, q1)
        self.assertAlmostEqual(six[0], 0.0, places=5)
        self.assertAlmostEqual(six[1], 1.0, places=5)
        self.assertAlmostEqual(six[3], -1.0, places=5)

    def test_active_mask_threshold(self):
        step = [0.0] * 40
        # 1 mm translation on arm 1 is > 0.05 mm threshold
        step[0] = 1.0
        mask = active_mask([step])
        self.assertTrue(mask[0])
        self.assertFalse(any(mask[1:]))

    def test_nan_rejected(self):
        row = _row(0)
        row['arm1_position_x'] = float('nan')
        with self.assertRaises(Exception):
            row_state(row)


def _fake_episode(n: int = 5, on_invalid: str = 'reject') -> EpisodeIR:
    samples = []
    for i in range(n):
        state = tuple([0.0] * 32)
        state = list(state)
        for arm in range(4):
            state[arm * 8 + 3] = 1.0     # qw
        samples.append(SampleIR(index=i, timeline_timestamp_ns=i * 33_000_000,
                                state=tuple(state), action=(0.0,) * 40,
                                chunk=((0.0,) * 40,), active_mask=(False,) * 4))
    return EpisodeIR(
        episode_id='e', session_id='s', task_id='needle_passing',
        instruction_id='needle_passing.task', instruction='Perform.',
        start_ns=0, end_ns=n * 33_000_000, reference_timeline_id='ref',
        spec=EpisodeSpec(on_invalid=on_invalid, chunk_steps=1),
        samples=samples,
        state_spec=SignalSpec('observation.state', STATE_NAMES, 'float32'),
        action_spec=SignalSpec('action', ACTION_NAMES, 'float32'))


class EpisodeValidatorTests(unittest.TestCase):
    def test_valid_episode(self):
        report = validate_episode(_fake_episode())
        self.assertTrue(report.ok, report.problems)
        self.assertEqual(report.metrics['state_dim'], 32)
        self.assertEqual(report.metrics['action_dim'], 40)

    def test_bad_quaternion_detected(self):
        episode = _fake_episode()
        episode.samples[0].state = tuple([2.0] * 32)
        report = validate_episode(episode)
        self.assertFalse(report.ok)
        self.assertTrue(any('quaternion' in p for p in report.problems))


if __name__ == '__main__':
    unittest.main()
