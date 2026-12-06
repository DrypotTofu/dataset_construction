"""Capture two GigE wrists with one periodic Action Command broadcaster."""
from __future__ import annotations

import argparse
import csv
import json
import logging
import queue
import threading
import time
from contextlib import ExitStack
from pathlib import Path

from domain.acquisition_time import host_realtime_ns

from infrastructure.acquisition.mvs.action_scheduler import PeriodicActionSchedule
from infrastructure.acquisition.capture_status import CaptureStatusTracker
from infrastructure.acquisition.frame_writer import writer_loop
# Live previews are disabled during recording to avoid extra encoding and disk I/O.
from infrastructure.acquisition.mvs.mvs_capture import (
    ActionCommandTrigger,
    ExposureAssociationError,
    MVSCapture,
    MVSError,
    sdk_context,
)
from infrastructure.acquisition.worker_support import (
    _enable_high_resolution_timer,
    _disable_high_resolution_timer,
    _set_capture_thread_priority,
    add_camera_worker_arguments,
)

logger = logging.getLogger(__name__)


def _camera_specs(values: list[str]) -> list[dict[str, str]]:
    cameras = []
    for value in values:
        stream_id, separator, ip_address = value.partition(',')
        if not separator or not stream_id or not ip_address:
            raise ValueError(f'invalid --camera {value!r}; expected stream_id,ip_address')
        cameras.append({'stream_id': stream_id, 'ip_address': ip_address})
    if len(cameras) != 2:
        raise ValueError('exactly two --camera arguments are required')
    return cameras


def _packet_delays(values: list[str]) -> dict[str, int]:
    delays = {}
    for value in values:
        stream_id, separator, raw = value.partition('=')
        if not separator:
            raise ValueError(f'invalid --packet-delay-ticks {value!r}')
        delays[stream_id] = int(raw)
    return delays


def record(args) -> None:
    group_dir = Path(args.out_dir)
    session_dir = group_dir.parent
    ready, stop = group_dir / args.ready_file, group_dir / args.stop_file
    cameras = _camera_specs(args.camera)
    packet_delays = _packet_delays(args.packet_delay_ticks)
    stream_ids = [camera['stream_id'] for camera in cameras]
    unknown_delays = set(packet_delays) - set(stream_ids)
    if unknown_delays:
        raise ValueError(f'unknown streams in packet delays: {sorted(unknown_delays)}')
    done = threading.Event()
    writers_done = threading.Event()
    errors = []
    error_lock = threading.Lock()
    ready_lock = threading.Lock()
    ready_streams = set()

    def failed(exc):
        with error_lock:
            errors.append(exc)
        done.set()

    trigger_origin_ns = args.trigger_origin_ns or host_realtime_ns() + args.clock_offset_ns
    schedule = PeriodicActionSchedule(
        trigger_origin_ns, fps=args.trigger_fps, phase_ns=args.trigger_phase_ns)
    config = {
        'schema_version': 1,
        'trigger_type': 'gige_action_command',
        'trigger_origin_ns': trigger_origin_ns,
        'trigger_fps': args.trigger_fps,
        'trigger_phase_ns': args.trigger_phase_ns,
        'action_device_key': args.action_device_key,
        'action_group_key': args.action_group_key,
        'action_group_mask': args.action_group_mask,
        'action_broadcast_address': args.action_broadcast_address,
        'action_ack_timeout_ms': args.action_ack_timeout_ms,
        'timestamp_policy': args.timestamp_policy,
        'cameras': cameras,
    }
    (group_dir / 'trigger_config.json').write_text(
        json.dumps(config, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')

    with ExitStack() as stack:
        channels = []
        for camera in cameras:
            stream_id = camera['stream_id']
            out = session_dir / stream_id
            out.mkdir(parents=False, exist_ok=False)
            metadata = stack.enter_context((out / 'metadata.csv').open(
                'x', encoding='utf-8-sig', newline=''))
            clocks = stack.enter_context((out / 'clock_sync.csv').open(
                'x', encoding='utf-8', newline=''))
            meta = csv.writer(metadata)
            meta.writerow(['index', 'timestamp_ns', 'pc_arrival_ns', 'timestamp_beijing',
                           'filename', 'width', 'height', 'device_timestamp_ns',
                           'device_frame_index', 'device_ticks', 'image_device_ticks',
                           'event_arrival_ns', 'timestamp_kind', 'timestamp_frequency_hz',
                           'clock_offset_ns', 'timestamp_association', 'exposure_start_ticks',
                           'reported_exposure_us', 'trigger_mode', 'trigger_source',
                           'trigger_activation'])
            clock = csv.writer(clocks)
            clock.writerow(['device_timestamp_ns', 'host_before_ns', 'host_after_ns',
                            'clock_offset_ns'])
            channels.append({
                **camera, 'out': out, 'metadata': metadata, 'clocks': clocks,
                'meta': meta, 'meta_lock': threading.Lock(), 'clock': clock,
                'frames': queue.Queue(maxsize=120),
                'writers': [], 'index': 0,
            })

        trigger_file = stack.enter_context((group_dir / 'trigger_events.csv').open(
            'x', encoding='utf-8', newline=''))
        trigger_log = csv.writer(trigger_file)
        trigger_log.writerow(['index', 'cycle_index', 'scheduled_timestamp_ns',
                              'send_before_ns', 'send_after_ns', 'schedule_error_ns',
                              'send_duration_ns', 'sdk_code', 'ack_count',
                              'ack_results_json'])

        sdk = stack.enter_context(sdk_context(args.sdk_path))
        action = ActionCommandTrigger(
            sdk, device_key=args.action_device_key, group_key=args.action_group_key,
            group_mask=args.action_group_mask,
            broadcast_address=args.action_broadcast_address,
            ack_timeout_ms=args.action_ack_timeout_ms)

        for channel in channels:
            capture = stack.enter_context(MVSCapture(sdk, channel['ip_address']))
            channel['capture'] = capture
            capture.start(
                timestamp_policy=args.timestamp_policy,
                width=args.width, height=args.height, fps=args.fps,
                packet_delay_ticks=packet_delays.get(channel['stream_id']),
                trigger_mode='action', action_device_key=args.action_device_key,
                action_group_key=args.action_group_key,
                action_group_mask=args.action_group_mask)

        def save_latch(channel, sample):
            ticks, before, after = sample
            channel['clock'].writerow([
                channel['capture'].device_to_ns(ticks), before, after, args.clock_offset_ns])
            channel['clocks'].flush()

        def committed(channel):
            with ready_lock:
                ready_streams.add(channel['stream_id'])
                if ready_streams == set(stream_ids) and not ready.exists():
                    for item in channels:
                        with item['meta_lock']:
                            item['metadata'].flush()
                    ready.write_text('ready', encoding='utf-8')

        for channel in channels:
            save_latch(channel, channel['capture'].clock_sample)
            status = CaptureStatusTracker(channel['out'], channel['stream_id'])
            for _ in range(max(1, args.writer_threads)):
                writer = threading.Thread(
                    target=writer_loop,
                    args=(channel['frames'], writers_done, channel['out'], channel['stream_id'],
                          args.image_format, args.png_compression,
                          channel['meta'], channel['meta_lock'],
                          lambda channel=channel: committed(channel), failed),
                    kwargs={'status': status}, daemon=True)
                channel['writers'].append(writer)

        started = time.monotonic()

        def read_channel(channel):
            _set_capture_thread_priority()
            capture = channel['capture']
            last_image = last_latch = time.monotonic()
            last_ticks = None
            try:
                while not done.is_set():
                    now = time.monotonic()
                    if now - last_latch >= 2:
                        save_latch(channel, min((capture.latch() for _ in range(3)),
                                                key=lambda sample: sample[2] - sample[1]))
                        last_latch = now
                    try:
                        item = capture.read(args.timestamp_policy, require_exposure_start=True)
                    except ExposureAssociationError as exc:
                        if time.monotonic() - last_image >= 5:
                            raise MVSError(
                                f"No unique ExposureEnd from {channel['ip_address']} "
                                f'for 5 seconds: {exc}') from exc
                        continue
                    if item is None:
                        if time.monotonic() - last_image >= 5:
                            raise MVSError(
                                f"No Action Command image from {channel['ip_address']} for 5 seconds")
                        continue
                    last_image = time.monotonic()
                    ticks = item.timestamp_ticks
                    if last_ticks is not None and ticks <= last_ticks:
                        raise MVSError(
                            f"Non-monotonic MVS timestamp at {channel['stream_id']} frame {item.block_id}")
                    last_ticks = ticks
                    if time.monotonic() - started < args.warmup_s:
                        continue
                    # Do not encode a second preview image on the capture path.
                    try:
                        channel['frames'].put_nowait((
                            channel['index'], capture.host_ns(ticks) + args.clock_offset_ns,
                            item.arrival_ns, item.image, capture.device_to_ns(ticks),
                            item.block_id, ticks, item.image_ticks, item.event_arrival_ns,
                            f"mvs_{args.timestamp_policy}", capture.frequency,
                            args.clock_offset_ns, item.association, item.exposure_start_ticks,
                            item.exposure_us, 'action', 'Action1', ''))
                    except queue.Full:
                        logger.warning('%s writer queue full, dropped frame %s',
                                       channel['stream_id'], item.block_id)
                    channel['index'] += 1
            except Exception as exc:
                failed(exc)

        def broadcast():
            _set_capture_thread_priority()
            start_host_ns = host_realtime_ns() + args.clock_offset_ns
            cycle, scheduled_ns = schedule.first_after(start_host_ns)
            index = 0
            try:
                while not done.is_set():
                    while not done.is_set():
                        # Schedule on the same host clock used by trigger_config
                        # and image timestamps. Avoid sleep(0): on Windows it can
                        # yield for several milliseconds. Sleep the coarse part,
                        # then spin for the final ~2 ms to protect the phase.
                        remaining_ns = scheduled_ns - (
                            host_realtime_ns() + args.clock_offset_ns)
                        if remaining_ns <= 0:
                            break
                        if remaining_ns > 2_000_000:
                            done.wait((remaining_ns - 1_000_000) / 1e9)
                    if done.is_set():
                        break
                    before_ns = host_realtime_ns() + args.clock_offset_ns
                    result = action.issue()
                    after_ns = host_realtime_ns() + args.clock_offset_ns
                    acknowledgements = result['acknowledgements']
                    trigger_log.writerow([
                        index, cycle, scheduled_ns, before_ns, after_ns,
                        before_ns - scheduled_ns, after_ns - before_ns,
                        result['sdk_code'], len(acknowledgements),
                        json.dumps(acknowledgements, ensure_ascii=False, separators=(',', ':'))])
                    trigger_file.flush()
                    if result['sdk_code'] != 0:
                        raise MVSError(
                            f"Action Command failed (MVS 0x{result['sdk_code'] & 0xffffffff:08x})")
                    bad = [ack for ack in acknowledgements if ack['status'] != 0]
                    if bad:
                        raise MVSError(f'Action Command camera acknowledgement failed: {bad}')
                    if args.action_ack_timeout_ms > 0:
                        acknowledged = {ack['ip_address'] for ack in acknowledgements
                                        if ack['status'] == 0}
                        missing = {camera['ip_address'] for camera in cameras} - acknowledged
                        if missing:
                            raise MVSError(
                                f'Action Command missing camera acknowledgement: {sorted(missing)}')
                    index += 1
                    cycle += 1
                    scheduled_ns = schedule.tick(cycle)
            except Exception as exc:
                failed(exc)

        readers = [threading.Thread(target=read_channel, args=(channel,),
                                    name=f"{channel['stream_id']}-reader", daemon=True)
                   for channel in channels]
        broadcaster = threading.Thread(target=broadcast, name='action-command-30hz', daemon=True)
        try:
            for channel in channels:
                for writer in channel['writers']:
                    writer.start()
            for reader in readers:
                reader.start()
            broadcaster.start()
            while not done.is_set() and not stop.exists():
                if args.duration is not None and time.monotonic() - started >= args.duration:
                    break
                time.sleep(0.05)
        finally:
            done.set()
            # The recorder bounds shutdown of this worker process. Keep the
            # SDK and output handles alive until all their users have exited.
            for producer in [broadcaster, *readers]:
                if producer.ident is not None:
                    producer.join()
            writers_done.set()
            for channel in channels:
                for writer in channel['writers']:
                    if writer.ident is not None:
                        writer.join()

    if errors:
        raise MVSError(f'Action Command capture failed: {errors[0]}') from errors[0]
    if not ready.exists():
        raise MVSError('Both Action Command cameras did not commit frames')


def main() -> int:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    parser = argparse.ArgumentParser(description=__doc__)
    add_camera_worker_arguments(parser)
    parser.add_argument('--camera', action='append', required=True,
                        help='stream_id,ip_address; provide exactly twice')
    parser.add_argument('--packet-delay-ticks', action='append', default=[],
                        help='stream_id=ticks')
    parser.add_argument('--sdk-path')
    parser.add_argument('--timestamp-policy', choices=['exposure_end', 'device_frame'],
                        default='exposure_end')
    parser.add_argument('--action-device-key', type=int, default=1)
    parser.add_argument('--action-group-key', type=int, default=1)
    parser.add_argument('--action-group-mask', type=int, default=1)
    parser.add_argument('--action-broadcast-address', default='255.255.255.255')
    parser.add_argument('--action-ack-timeout-ms', type=int, default=0)
    parser.add_argument('--trigger-fps', type=float, default=30.0)
    parser.add_argument('--trigger-phase-ns', type=int, default=0)
    parser.add_argument('--trigger-origin-ns', type=int, default=0)
    args = parser.parse_args()
    try:
        record(args)
    except Exception:
        logger.exception('Dual Action Command capture failed')
        return 1
    finally:
        group_dir = Path(args.out_dir)
        for flag in (args.ready_file, args.stop_file):
            (group_dir / flag).unlink(missing_ok=True)
    return 0


if __name__ == '__main__':
    _enable_high_resolution_timer()
    try:
        raise SystemExit(main())
    finally:
        _disable_high_resolution_timer()
