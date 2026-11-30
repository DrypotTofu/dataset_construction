"""Short hardware-only probe for the dual MVS Action Command implementation."""
from __future__ import annotations

import json
import threading
import time
import traceback
from contextlib import ExitStack
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
import sys
sys.path.insert(0, str(ROOT / 'src'))

from infrastructure.acquisition.mvs.action_scheduler import PeriodicActionSchedule
from infrastructure.acquisition.mvs.mvs_capture import (
    ActionCommandTrigger, ExposureAssociationError, MVSCapture, sdk_context,
)
from domain.acquisition_time import host_realtime_ns
from infrastructure.acquisition.worker_support import (
    _enable_high_resolution_timer, _disable_high_resolution_timer,
)
from domain.alignment.action_phase import associate_exposures_to_schedule

OUT = ROOT / 'var/action_probe/latest.json'
IPS = ['169.254.94.1', '169.254.25.1']


def stats(values):
    values = np.asarray(values, dtype=np.float64) / 1e6
    if not values.size:
        return None
    return {'count': int(values.size), 'mean_ms': float(np.mean(values)),
            'median_ms': float(np.median(values)),
            'p95_ms': float(np.percentile(values, 95)),
            'max_ms': float(np.max(values))}


def run():
    report = {'cameras': {}, 'trigger_count': 0, 'status': 'running'}
    with ExitStack() as stack:
        sdk = stack.enter_context(sdk_context())
        action = ActionCommandTrigger(sdk, device_key=1, group_key=1, group_mask=1,
                                      broadcast_address='255.255.255.255', ack_timeout_ms=1)
        captures = {}
        frames = {ip: [] for ip in IPS}
        errors = {ip: [] for ip in IPS}
        association_errors = {ip: 0 for ip in IPS}
        done = threading.Event()
        for ip in IPS:
            capture = stack.enter_context(MVSCapture(sdk, ip))
            capture.start(timestamp_policy='exposure_end', width=1280, height=720, fps=30,
                          trigger_mode='action', action_device_key=1,
                          action_group_key=1, action_group_mask=1)
            captures[ip] = capture

        def read_camera(ip):
            capture = captures[ip]
            while not done.is_set():
                try:
                    item = capture.read('exposure_end')
                except ExposureAssociationError:
                    association_errors[ip] += 1
                    continue
                except Exception as exc:
                    errors[ip].append(str(exc))
                    done.set()
                    return
                if item is None:
                    continue
                frames[ip].append({
                    'block_id': item.block_id,
                    'exposure_end_ns': capture.host_ns(item.timestamp_ticks),
                    'arrival_ns': item.arrival_ns,
                    'exposure_us': item.exposure_us,
                    'association': item.association,
                    'shape': list(item.image.shape),
                })

        readers = [threading.Thread(target=read_camera, args=(ip,), daemon=True) for ip in IPS]
        for reader in readers:
            reader.start()
        origin_ns = host_realtime_ns() + 100_000_000
        schedule = PeriodicActionSchedule(origin_ns, fps=30)
        start_mono_ns = time.monotonic_ns() + 100_000_000
        events = []
        try:
            for cycle in range(90):
                scheduled = schedule.tick(cycle)
                target = start_mono_ns + scheduled - origin_ns
                while (remaining := target - time.monotonic_ns()) > 0:
                    if remaining > 2_000_000:
                        time.sleep((remaining - 1_000_000) / 1e9)
                    elif remaining > 100_000:
                        time.sleep(0)
                before = host_realtime_ns()
                result = action.issue()
                after = host_realtime_ns()
                events.append({'cycle_index': cycle, 'scheduled_timestamp_ns': scheduled,
                               'send_before_ns': before, 'send_after_ns': after, **result})
                if result['sdk_code'] != 0:
                    raise RuntimeError(f'Action Command SDK error: {result}')
                if any(ack['status'] != 0 for ack in result['acknowledgements']):
                    raise RuntimeError(f'Action Command ACK error: {result}')
            time.sleep(0.5)
        finally:
            done.set()
            for reader in readers:
                reader.join(timeout=5)
        if any(errors.values()):
            raise RuntimeError(f'reader errors: {errors}')
        report['trigger_count'] = len(events)
        report['acknowledgement_counts'] = {
            str(count): sum(len(event['acknowledgements']) == count for event in events)
            for count in sorted({len(event['acknowledgements']) for event in events})}
        report['schedule_error'] = stats(np.abs(np.asarray([
            event['send_before_ns'] - event['scheduled_timestamp_ns'] for event in events])))
        report['send_duration'] = stats(np.asarray([
            event['send_after_ns'] - event['send_before_ns'] for event in events]))
        scheduled = np.asarray([event['scheduled_timestamp_ns'] for event in events], dtype=np.int64)
        cycles = np.asarray([event['cycle_index'] for event in events], dtype=np.int64)
        for ip in IPS:
            exposure = np.asarray([frame['exposure_end_ns'] for frame in frames[ip]], dtype=np.int64)
            delays, selected = associate_exposures_to_schedule(exposure, scheduled, cycles)
            report['cameras'][ip] = {
                'frames': len(frames[ip]),
                'association_errors': association_errors[ip],
                'first_frame': frames[ip][0] if frames[ip] else None,
                'last_frame': frames[ip][-1] if frames[ip] else None,
                'scheduled_to_exposure_end': stats(delays),
                'unique_trigger_cycles': int(np.unique(selected).size),
                'exposure_interval': stats(np.diff(exposure)),
                'observed_fps': ((len(exposure) - 1) * 1e9 / int(exposure[-1] - exposure[0]))
                    if len(exposure) > 1 else 0,
            }
            if len(frames[ip]) < 80:
                raise RuntimeError(f'{ip}: only {len(frames[ip])} frames from 90 triggers')
        report['status'] = 'passed'
        return report


_enable_high_resolution_timer()
try:
    try:
        result = run()
    except Exception as exc:
        result = {'status': 'failed', 'error': str(exc), 'traceback': traceback.format_exc()}
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        raise
    else:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(json.dumps(result, ensure_ascii=False, indent=2))
finally:
    _disable_high_resolution_timer()
