"""Audit one short dual-worker hardware run without changing its data."""
from __future__ import annotations

import csv
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from infrastructure.config.acquisition import iter_camera_sources
from domain.alignment.action_phase import associate_exposures_to_schedule
from infrastructure.persistence.alignment_inputs import load_camera_track
from domain.alignment.trigger_phase import distribution_ms
from domain.streams import StreamSpec

session = Path(sys.argv[1]).resolve()
with (session / 'wrist.action/trigger_events.csv').open(encoding='utf-8', newline='') as handle:
    events = list(csv.DictReader(handle))
scheduled = np.asarray([int(row['scheduled_timestamp_ns']) for row in events], dtype=np.int64)
cycles = np.asarray([int(row['cycle_index']) for row in events], dtype=np.int64)
before = np.asarray([int(row['send_before_ns']) for row in events], dtype=np.int64)
after = np.asarray([int(row['send_after_ns']) for row in events], dtype=np.int64)
report = {
    'session': str(session),
    'trigger_count': len(events),
    'scheduled_frequency_hz': (len(events) - 1) * 1e9 / int(scheduled[-1] - scheduled[0]),
    'schedule_error_ms': distribution_ms(np.abs(before - scheduled)),
    'send_duration_ms': distribution_ms(after - before),
    'all_both_acknowledged_fraction': float(np.mean([
        int(row['sdk_code']) == 0 and len(json.loads(row['ack_results_json'])) == 2
        and all(ack['status'] == 0 for ack in json.loads(row['ack_results_json']))
        for row in events])),
    'cameras': {},
}
assigned = {}
tracks = {}
for sid in ('wrist.arm_1', 'wrist.arm_3'):
    with (session / sid / 'metadata.csv').open(encoding='utf-8-sig', newline='') as handle:
        rows = list(csv.DictReader(handle))
    assert all(row['filename'] and (session / sid / row['filename']).is_file() for row in rows)
    assert len({row['filename'] for row in rows}) == len(rows)
    spec = StreamSpec(stream_id=sid, modality='image', role='wrist',
                      source_type='mvs_action_camera_process', path=sid,
                      clock_domain='device', metadata={'timestamp_source': 'mvs_exposure_end'})
    track = load_camera_track(session, spec)
    tracks[sid] = track.source_timestamps_ns
    delays, selected = associate_exposures_to_schedule(track.source_timestamps_ns, scheduled, cycles)
    assigned[sid] = dict(zip(selected.tolist(), track.source_timestamps_ns.tolist()))
    report['cameras'][sid] = {
        'metadata_rows': len(rows),
        'png_files': len(list((session / sid).glob('*.png'))),
        'clock_latches': sum(1 for _ in (session / sid / 'clock_sync.csv').open(encoding='utf-8')) - 1,
        'observed_fps': ((track.frame_count - 1) * 1e9 /
                         int(track.source_timestamps_ns[-1] - track.source_timestamps_ns[0])),
        'scheduled_to_exposure_end_ms': distribution_ms(delays),
        'unique_trigger_cycles': int(np.unique(selected).size),
        'trigger_mode_values': sorted({row['trigger_mode'] for row in rows}),
        'trigger_source_values': sorted({row['trigger_source'] for row in rows}),
        'association_values': sorted({row['timestamp_association'] for row in rows}),
    }
common = sorted(set(assigned['wrist.arm_1']) & set(assigned['wrist.arm_3']))
report['paired_wrist_exposure_skew_ms'] = distribution_ms(np.asarray([
    abs(assigned['wrist.arm_1'][cycle] - assigned['wrist.arm_3'][cycle]) for cycle in common]))
report['paired_cycles'] = len(common)
out = session / 'wrist.action/worker_metrics.json'
out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
print(json.dumps(report, ensure_ascii=False, indent=2))
