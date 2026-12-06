"""Hikrobot MVS GigE transport, loaded only by capture and device probes."""
from __future__ import annotations

import ctypes as ct
import importlib
import logging
import math
import os
import sys
import threading
import time
from contextlib import contextmanager
from collections import deque
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path

import numpy as np

from domain.acquisition_time import host_realtime_ns
from infrastructure.runtime_paths import log_dir

logger = logging.getLogger(__name__)
_mvs_dll_handle = None


class MVSError(RuntimeError):
    pass


class ExposureAssociationError(MVSError):
    """An image has no unique hardware exposure-end event."""


def check(code: int, operation: str) -> None:
    if code != 0:
        raise MVSError(f'{operation} failed (MVS 0x{code & 0xffffffff:08x})')


def _runtime_candidates(binding_dir: Path) -> list[Path]:
    """Locate the MVS runtime in both vendor-supported installation layouts."""
    arch = 'Win64_x64' if sys.maxsize > 2**32 else 'Win32_i86'
    configured = os.environ.get('DATACOLLECTION_MVS_RUNTIME')
    if configured:
        return [Path(configured)]
    candidates = []
    # Development/Samples/Python/MvImport -> <MVS root>/Runtime/<arch>.
    if len(binding_dir.parents) > 3:
        candidates.append(binding_dir.parents[3] / 'Runtime' / arch)
    # The standalone runtime installer uses Common Files even for Win64.
    for name, fallback in (
        ('CommonProgramFiles(x86)', 'C:/Program Files (x86)/Common Files'),
        ('CommonProgramFiles', 'C:/Program Files/Common Files'),
    ):
        candidates.append(Path(os.environ.get(name, fallback)) / 'MVS' / 'Runtime' / arch)
    return list(dict.fromkeys(candidates))


def _preload_runtime(binding_dir: Path) -> None:
    """Preload by full path because the vendor binding uses WinDLL(winmode=0)."""
    global _mvs_dll_handle
    if _mvs_dll_handle is not None:
        return
    for runtime in _runtime_candidates(binding_dir):
        dll = runtime / 'MvCameraControl.dll'
        if dll.is_file():
            _mvs_dll_handle = ct.WinDLL(str(dll))
            logger.info('Preloaded MVS runtime: %s', dll)
            return


def load_sdk(sdk_path: str | None = None):
    relative = Path('Development/Samples/Python/MvImport')
    configured = sdk_path or os.environ.get('DATACOLLECTION_MVS_PYTHON')
    candidates = ([Path(configured)] if configured else
                  [Path('D:/ProgramFiles/MVS') / relative,
                   *(Path(os.environ[name]) / 'MVS' / relative
                     for name in ('ProgramFiles', 'ProgramFiles(x86)') if name in os.environ)])
    for folder in candidates:
        if (folder / 'MvCameraControl_class.py').is_file():
            sys.path.insert(0, str(folder.resolve()))
            try:
                _preload_runtime(folder)
                return importlib.import_module('MvCameraControl_class')
            except (ImportError, OSError) as exc:
                raise MVSError(f'Could not load MVS SDK from {folder}: {exc}') from exc
            finally:
                sys.path.pop(0)
    raise MVSError('MVS Python bindings not found. Set DATACOLLECTION_MVS_PYTHON to the SDK MvImport directory.')


@contextmanager
def sdk_context(sdk_path: str | None = None):
    sdk = load_sdk(sdk_path)
    _configure_sdk_log_path(sdk)
    check(sdk.MvCamera.MV_CC_Initialize(), 'initialize')
    try:
        yield sdk
    finally:
        sdk.MvCamera.MV_CC_Finalize()


def _configure_sdk_log_path(sdk) -> None:
    # The SDK ignores this legacy API when its Windows log service is enabled.
    # In that case the service uses its own machine-wide Path.ini settings.
    if not hasattr(sdk.MvCamera, 'MV_CC_SetSDKLogPath'):
        return
    directory = log_dir('mvs')
    try:
        directory.mkdir(parents=True, exist_ok=True)
        check(sdk.MvCamera().MV_CC_SetSDKLogPath(str(directory)), 'set SDK log path')
    except (OSError, UnicodeError, MVSError, AttributeError) as exc:
        logger.warning('Unable to set the MVS SDK log directory to %s: %s', directory, exc)


def _devices(sdk):
    devices = sdk.MV_CC_DEVICE_INFO_LIST()
    check(sdk.MvCamera.MV_CC_EnumDevices(sdk.MV_GIGE_DEVICE, devices), 'enumerate GigE cameras')
    for i in range(devices.nDeviceNum):
        info = devices.pDeviceInfo[i].contents
        gige = info.SpecialInfo.stGigEInfo
        yield str(IPv4Address(gige.nCurrentIp)), info, gige


def list_devices(sdk_path: str | None = None) -> list[dict]:
    with sdk_context(sdk_path) as sdk:
        return [{'ip_address': ip, 'model': bytes(info.chModelName).split(b'\0', 1)[0].decode(errors='replace')}
                for ip, _, info in _devices(sdk)]


def ticks64(high: int, low: int) -> int:
    return (int(high) << 32) | int(low)


class ExposureEvents:
    """Match events on the device clock, with or without firmware BlockId."""

    def __init__(self):
        self._ends = deque(maxlen=512)
        self._starts = deque(maxlen=512)
        self._condition = threading.Condition()

    def add(self, block: int, ticks: int, arrival_ns: int, *, start: bool = False) -> None:
        if not ticks:
            return
        with self._condition:
            (self._starts if start else self._ends).append((block, ticks, arrival_ns))
            self._condition.notify_all()

    def take(self, block: int, image_ticks: int, frequency: int,
             exposure_us: float | None, timeout: float = 0.075, *,
             frame_period_ticks: int | None = None,
             require_start: bool = False) -> tuple[int, int, str, int | None]:
        """Return the camera's actual end event and the basis for its association."""
        deadline = time.monotonic() + timeout
        tolerance = max(1, frequency // 200_000)  # ±5 µs from image time to ExposureStart
        if exposure_us is not None and math.isfinite(exposure_us) and exposure_us > 0:
            lower = max(0.0, exposure_us - max(250.0, exposure_us * 0.05)) * frequency / 1e6
            upper = (exposure_us + max(2_000.0, exposure_us * 0.05)) * frequency / 1e6
        else:
            lower = upper = None
        with self._condition:
            while True:
                exact = [event for event in self._ends if block and event[0] == block
                         and event[1] >= image_ticks]
                if len(exact) > 1:
                    raise ExposureAssociationError(f'Ambiguous ExposureEnd BlockId for frame {block}')
                starts = sorted({ticks for _, ticks, _ in self._starts})
                same_block = {ticks for event_block, ticks, _ in self._starts
                              if exact and event_block == block and ticks < exact[0][1]}
                matches = sorted(same_block) or [ticks for ticks in starts if abs(ticks - image_ticks) <= tolerance]
                if len(matches) > 1:
                    raise ExposureAssociationError(f'Ambiguous ExposureStart for frame {block}')
                if exact:
                    start_ticks = matches[0] if matches and matches[0] < exact[0][1] else None
                    if start_ticks is not None or not require_start:
                        self._ends.remove(exact[0])
                        return exact[0][1], exact[0][2], 'block_id', start_ticks
                elif matches and lower is not None:
                    start_ticks = matches[0]
                    next_start = next((ticks for ticks in starts if ticks > start_ticks), None)
                    separated = frame_period_ticks is not None and upper < frame_period_ticks / 2
                    if next_start is not None or separated:
                        candidates = [event for event in self._ends if event[0] == 0
                                      and lower <= event[1] - start_ticks <= upper
                                      and (next_start is None or event[1] < next_start)]
                        if len(candidates) > 1:
                            raise ExposureAssociationError(f'Ambiguous ExposureEnd for frame {block}')
                        if candidates:
                            self._ends.remove(candidates[0])
                            return candidates[0][1], candidates[0][2], 'exposure_window', start_ticks
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ExposureAssociationError(
                        f'No unique ExposureEnd for frame {block} (image ticks={image_ticks}, '
                        f'ExposureStart match={bool(matches)}, exposure_us={exposure_us})')
                self._condition.wait(remaining)


@dataclass(frozen=True)
class MVSFrame:
    image: np.ndarray
    block_id: int
    image_ticks: int
    timestamp_ticks: int
    arrival_ns: int
    event_arrival_ns: int | None
    association: str
    exposure_start_ticks: int | None
    exposure_us: float | None


class MVSCapture:
    def __init__(self, sdk, ip_address: str):
        self.sdk = sdk
        self.cam = sdk.MvCamera()
        self.events = ExposureEvents()
        self.callbacks = {}
        self.grabbing = False
        self.frequency = 0
        self.clock_sample = None
        self.fixed_exposure_us = None
        self.frame_period_ticks = None
        self.previous_packet_delay = None
        self.trigger_restore_required = False
        matches = [dev for ip, dev, _ in _devices(sdk) if ip == ip_address]
        if len(matches) != 1:
            raise MVSError(f'expected one MVS GigE device at {ip_address}, found {len(matches)}')
        check(self.cam.MV_CC_CreateHandle(matches[0]), 'create camera handle')
        try:
            result = self.cam.MV_CC_OpenDevice(sdk.MV_ACCESS_Exclusive, 0)
            if result == sdk.MV_E_ACCESS_DENIED:
                raise MVSError(f'{ip_address} denied exclusive access (MVS 0x80000203); '
                               'release control in MVS Client or the other host using this camera')
            check(result, 'open camera')
        except Exception:
            self.cam.MV_CC_DestroyHandle()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        try:
            if self.grabbing:
                self.cam.MV_CC_StopGrabbing()
            if self.trigger_restore_required:
                code = self.cam.MV_CC_SetEnumValue(
                    'TriggerMode', self.sdk.MV_TRIGGER_MODE_OFF)
                if code:
                    logger.error('Could not restore TriggerMode=OFF (MVS 0x%08x)',
                                 code & 0xffffffff)
                else:
                    self.trigger_restore_required = False
            if self.previous_packet_delay is not None:
                code = self.cam.MV_CC_SetIntValueEx('GevSCPD', self.previous_packet_delay)
                if code:
                    logger.error('Could not restore GevSCPD to %d (MVS 0x%08x)',
                                 self.previous_packet_delay, code & 0xffffffff)
        finally:
            try:
                self.cam.MV_CC_CloseDevice()
            finally:
                self.cam.MV_CC_DestroyHandle()

    def _integer(self, node: str) -> int:
        value = self.sdk.MVCC_INTVALUE_EX()
        check(self.cam.MV_CC_GetIntValueEx(node, value), f'read {node}')
        return int(value.nCurValue)

    def latch(self) -> tuple[int, int, int]:
        """Bracket a camera-clock latch with host realtime samples."""
        before = host_realtime_ns()
        check(self.cam.MV_CC_SetCommandValue('GevTimestampControlLatch'), 'latch device clock')
        after = host_realtime_ns()
        ticks = self._integer('GevTimestampValue')
        if after < before:
            raise MVSError('host realtime changed during device clock latch')
        return ticks, before, after

    def device_to_ns(self, ticks: int) -> int:
        return (int(ticks) * 1_000_000_000 + self.frequency // 2) // self.frequency

    def host_ns(self, ticks: int) -> int:
        anchor, before, after = self.clock_sample
        return (before + after) // 2 + self.device_to_ns(ticks - anchor)

    def _enable_event(self, name: str, *, start: bool) -> None:
        def on_event(pointer, _):
            arrival = host_realtime_ns()
            event = pointer.contents
            self.events.add(ticks64(event.nBlockIdHigh, event.nBlockIdLow),
                            ticks64(event.nTimestampHigh, event.nTimestampLow), arrival, start=start)

        sdk = self.sdk
        callback_type = sdk.get_platform_functype()(None, ct.POINTER(sdk.MV_EVENT_OUT_INFO),
                                                   ct.c_void_p)
        self.callbacks[name] = callback_type(on_event)
        check(self.cam.MV_CC_RegisterEventCallBackEx(name, self.callbacks[name], None),
              f'register {name}')
        check(self.cam.MV_CC_EventNotificationOn(name), f'enable {name}')

    def start(self, *, timestamp_policy: str, width: int | None = None,
              height: int | None = None, fps: int | None = None,
              packet_delay_ticks: int | None = None,
              trigger_mode: str = 'continuous', trigger_source: str = 'Line0',
              trigger_activation: str = 'RisingEdge',
              action_device_key: int = 1, action_group_key: int = 1,
              action_group_mask: int = 1) -> None:
        sdk = self.sdk
        if trigger_mode not in ('continuous', 'hardware', 'action'):
            raise MVSError(f'unsupported trigger mode: {trigger_mode!r}')
        check(self.cam.MV_CC_SetEnumValue('TriggerMode', sdk.MV_TRIGGER_MODE_OFF),
              'disable triggering before configuration')
        if trigger_mode == 'hardware':
            check(self.cam.MV_CC_SetEnumValueByString('TriggerSource', trigger_source),
                  f'set trigger source {trigger_source}')
            check(self.cam.MV_CC_SetEnumValueByString('TriggerActivation', trigger_activation),
                  f'set trigger activation {trigger_activation}')
        elif trigger_mode == 'action':
            check(self.cam.MV_CC_SetEnumValueByString('TriggerSource', 'Action1'),
                  'set Action1 trigger source')
            for node, value in (('ActionDeviceKey', action_device_key),
                                ('ActionGroupKey', action_group_key),
                                ('ActionGroupMask', action_group_mask)):
                check(self.cam.MV_CC_SetIntValueEx(node, int(value)), f'set {node}')
        packet = self.cam.MV_CC_GetOptimalPacketSize()
        if packet > 0:
            check(self.cam.MV_CC_SetIntValue('GevSCPSPacketSize', packet), 'set GigE packet size')
        if packet_delay_ticks is not None:
            self.previous_packet_delay = self._integer('GevSCPD')
            check(self.cam.MV_CC_SetIntValueEx('GevSCPD', packet_delay_ticks), 'set GigE packet delay')
            logger.info('MVS GevSCPD %d -> %d ticks', self.previous_packet_delay, packet_delay_ticks)
        for node, value in (('Width', width), ('Height', height)):
            if value is not None:
                check(self.cam.MV_CC_SetIntValue(node, value), f'set {node.lower()}')
        if fps is not None:
            check(self.cam.MV_CC_SetBoolValue('AcquisitionFrameRateEnable', True), 'enable frame rate control')
            check(self.cam.MV_CC_SetFloatValue('AcquisitionFrameRate', fps), 'set frame rate')
        self.frequency = self._integer('GevTimestampTickFrequency')
        if self.frequency <= 0:
            raise MVSError('camera reports an invalid timestamp frequency')
        rate = sdk.MVCC_FLOATVALUE()
        if self.cam.MV_CC_GetFloatValue('ResultingFrameRate', rate) == 0 and rate.fCurValue > 0:
            self.frame_period_ticks = round(self.frequency / rate.fCurValue)
        check(self.cam.MV_CC_SetImageNodeNum(12), 'allocate camera image buffers')
        check(self.cam.MV_CC_SetGrabStrategy(sdk.MV_GrabStrategy_OneByOne), 'set ordered image retrieval')
        self.clock_sample = min((self.latch() for _ in range(7)), key=lambda item: item[2] - item[1])
        if timestamp_policy == 'exposure_end':
            self._enable_event('ExposureEnd', start=False)
            try:
                self._enable_event('ExposureStart', start=True)
            except MVSError:
                # Some firmware supplies the ExposureEnd BlockId directly.
                if trigger_mode == 'action':
                    raise
            auto, exposure = sdk.MVCC_ENUMVALUE(), sdk.MVCC_FLOATVALUE()
            if (self.cam.MV_CC_GetEnumValue('ExposureAuto', auto) == 0 and auto.nCurValue == 0
                    and self.cam.MV_CC_GetFloatValue('ExposureTime', exposure) == 0):
                self.fixed_exposure_us = float(exposure.fCurValue)
        if trigger_mode in ('hardware', 'action'):
            check(self.cam.MV_CC_SetEnumValue('TriggerMode', sdk.MV_TRIGGER_MODE_ON),
                  f'enable {trigger_mode} triggering')
            self.trigger_restore_required = True
        check(self.cam.MV_CC_StartGrabbing(), 'start grabbing')
        self.grabbing = True

    def read(self, timestamp_policy: str, timeout_ms: int = 250, *, require_exposure_start: bool = False):
        sdk = self.sdk
        frame = sdk.MV_FRAME_OUT()
        result = self.cam.MV_CC_GetImageBuffer(frame, timeout_ms)
        arrival = host_realtime_ns()
        if result == sdk.MV_E_NODATA:
            return None
        check(result, 'get image buffer')
        try:
            info = frame.stFrameInfo
            frame_id = int(info.nFrameNum)
            frame_ticks = ticks64(info.nDevTimeStampHigh, info.nDevTimeStampLow)
            exposure = float(info.fExposureTime) if info.fExposureTime > 0 else self.fixed_exposure_us
            if timestamp_policy == 'exposure_end':
                ticks, event_arrival, association, start_ticks = self.events.take(
                    frame_id, frame_ticks, self.frequency, exposure,
                    frame_period_ticks=self.frame_period_ticks, require_start=require_exposure_start)
            else:
                if not frame_ticks:
                    raise MVSError('camera frame has no device timestamp')
                ticks, event_arrival = frame_ticks, None
                association, start_ticks = 'device_frame', None
            image = self._convert(frame)
        finally:
            check(self.cam.MV_CC_FreeImageBuffer(frame), 'free image buffer')
        return MVSFrame(image, frame_id, frame_ticks, ticks, arrival, event_arrival,
                        association, start_ticks, exposure)

    def _convert(self, frame):
        sdk = self.sdk
        info = frame.stFrameInfo
        width = int(info.nWidth or info.nExtendWidth)
        height = int(info.nHeight or info.nExtendHeight)
        if width <= 0 or height <= 0:
            raise MVSError('invalid frame dimensions')
        dst = np.empty((height, width, 3), dtype=np.uint8)
        params = sdk.MV_CC_PIXEL_CONVERT_PARAM_EX()
        params.nWidth, params.nHeight = width, height
        params.enSrcPixelType = info.enPixelType
        params.pSrcData = frame.pBufAddr
        params.nSrcDataLen = info.nFrameLen
        params.enDstPixelType = sdk.PixelType_Gvsp_BGR8_Packed
        params.pDstBuffer = dst.ctypes.data_as(ct.POINTER(ct.c_ubyte))
        params.nDstBufferSize = dst.nbytes
        check(self.cam.MV_CC_ConvertPixelTypeEx(params), 'convert image to BGR8')
        if params.nDstLen != dst.nbytes:
            raise MVSError('MVS returned an incomplete image')
        return dst


class ActionCommandTrigger:
    """Issue one GigE Action Command broadcast to all matching cameras."""

    def __init__(self, sdk, *, device_key: int = 1, group_key: int = 1,
                 group_mask: int = 1, broadcast_address: str = '255.255.255.255',
                 ack_timeout_ms: int = 0):
        self.sdk = sdk
        self.device_key = int(device_key)
        self.group_key = int(group_key)
        self.group_mask = int(group_mask)
        self.broadcast_address = str(broadcast_address)
        self.ack_timeout_ms = int(ack_timeout_ms)

    def issue(self) -> dict:
        info = self.sdk.MV_ACTION_CMD_INFO()
        info.nDeviceKey = self.device_key
        info.nGroupKey = self.group_key
        info.nGroupMask = self.group_mask
        info.bActionTimeEnable = 0
        info.pBroadcastAddress = self.broadcast_address.encode('ascii')
        info.nTimeOut = self.ack_timeout_ms
        results = self.sdk.MV_ACTION_CMD_RESULT_LIST()
        code = self.sdk.MvCamera.MV_GIGE_IssueActionCommand(info, results)
        acknowledgements = []
        for i in range(int(results.nNumResults)):
            result = results.pResults[i]
            acknowledgements.append({
                'ip_address': bytes(result.strDeviceAddress).split(b'\0', 1)[0].decode(
                    'ascii', errors='replace'),
                'status': int(result.nStatus),
            })
        return {'sdk_code': int(code), 'acknowledgements': acknowledgements}


def grab_frame(ip_address: str, sdk_path: str | None = None,
               timestamp_policy: str = 'exposure_end',
               packet_delay_ticks: int | None = None, *,
               width: int | None = None, height: int | None = None,
               fps: int | None = None, trigger_mode: str = 'continuous',
               trigger_source: str = 'Line0',
               trigger_activation: str = 'RisingEdge'):
    with sdk_context(sdk_path) as sdk, MVSCapture(sdk, ip_address) as capture:
        capture.start(timestamp_policy=timestamp_policy, width=width, height=height,
                      fps=fps, packet_delay_ticks=packet_delay_ticks,
                      trigger_mode=trigger_mode, trigger_source=trigger_source,
                      trigger_activation=trigger_activation)
        last_error = None
        for _ in range(12):
            try:
                frame = capture.read(timestamp_policy)
            except ExposureAssociationError as exc:
                last_error = exc
                continue
            if frame is not None:
                return frame.image
        if last_error is not None:
            raise last_error
        raise MVSError(f'camera {ip_address} did not produce an image')
