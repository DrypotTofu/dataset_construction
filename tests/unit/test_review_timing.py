import signal
import unittest
from unittest.mock import Mock, patch

import numpy as np

from infrastructure.acquisition.twincat.source import TwinCATConfig, TwinCATSource
from interfaces.cli.manual_acquisition import wait_for_enter
from domain.timeline import TimelineError, coerce_ns
from domain.kinematics.fk import MDHLink, _link_transform, fk


class ReviewTimingTests(unittest.TestCase):
    def test_pc_cycle_uses_the_host_timestamp_at_the_start_of_the_request(self):
        with patch('infrastructure.acquisition.twincat.source.load_ads'):
            source = TwinCATSource(TwinCATConfig(
                timestamp_mode='pc_cycle', symbols={'instrument_types': 'mock_symbol'},
            ))
        request_start = 1_700_000_001_004_999_937

        def read_once(_):
            source._stop_event.set()
            return {'instrument_types': [1, 2, 3, 4]}

        with (patch.object(source, '_open_connection', return_value=Mock()),
              patch.object(source, '_read_arrays', side_effect=read_once),
              patch('infrastructure.acquisition.twincat.source.host_realtime_ns',
                    side_effect=[request_start, request_start + 100_000])):
            source._connection_worker(0)

        sample = source.output_queue.get_nowait()
        self.assertEqual(sample.timestamp_ns, request_start)
        self.assertEqual(sample.metadata['pc_cycle_start_ns'], request_start)

    def test_interrupt_at_start_does_not_call_the_recording_shutdown_handler(self):
        unexpected_stop = Mock()
        previous = signal.signal(signal.SIGINT, unexpected_stop)
        try:
            with patch('builtins.input', side_effect=lambda _: signal.raise_signal(signal.SIGINT)):
                with self.assertRaises(KeyboardInterrupt):
                    wait_for_enter('START')
            self.assertIs(signal.getsignal(signal.SIGINT), unexpected_stop)
            unexpected_stop.assert_not_called()
        finally:
            signal.signal(signal.SIGINT, previous)

    def test_integer_coercion_keeps_epoch_precision_in_every_unit(self):
        value = 1_700_000_001_004_999_937
        for unit, multiplier in (('ns', 1), ('us', 1_000),
                                 ('ms', 1_000_000), ('s', 1_000_000_000)):
            with self.subTest(unit=unit):
                self.assertEqual(coerce_ns(value, unit=unit), value * multiplier)
        with self.assertRaises(TimelineError):
            coerce_ns(float('inf'))

    def test_modified_dh_matches_the_documented_transform_product(self):
        rx = np.array([[1, 0, 0, 0], [0, 0, -1, 0], [0, 1, 0, 0], [0, 0, 0, 1]])
        rz = np.array([[0, -1, 0, 0], [1, 0, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]])
        tx = np.eye(4)
        tx[0, 3] = 2
        tz = np.eye(4)
        tz[2, 3] = 3
        actual = _link_transform(MDHLink(a=2, alpha=90, d=3, theta=90), 0)
        np.testing.assert_allclose(actual, rx @ tx @ rz @ tz, atol=1e-12)
        with self.assertRaises(ValueError):
            fk(1, [0.0] * 10)
