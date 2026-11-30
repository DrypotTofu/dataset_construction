import unittest

from domain.alignment.columns import stream_column, stream_column_key


class AlignmentColumnTests(unittest.TestCase):
    def test_stream_ids_use_one_canonical_column_mapping(self):
        self.assertEqual(stream_column_key('endoscope.left'), 'endoscope_left')
        self.assertEqual(stream_column_key('wrist-arm:1'), 'wrist_arm_1')
        self.assertEqual(stream_column('endoscope.left', 'filename'),
                         'endoscope_left.filename')

    def test_lossy_mapping_exposes_collisions_for_producer_validation(self):
        self.assertEqual(stream_column_key('endoscope.left'),
                         stream_column_key('endoscope-left'))


if __name__ == '__main__':
    unittest.main()
