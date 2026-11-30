"""FastAPI application for the datacollection Web platform (T15 v0 skeleton).

Endpoints
---------
GET  /api/sessions                        list sessions
GET  /api/sessions/{name}                 session info (rows, cameras, annotations)
GET  /api/sessions/{name}/alignment       motion-curve data (?stride=)
GET  /api/sessions/{name}/frames/{cam}/{row}?max_width=   JPEG preview frame
POST /api/sessions/{name}/frames/batch    base64 JPEG map for prefetch windows
GET  /api/sessions/{name}/annotations     read annotations.json
PUT  /api/sessions/{name}/annotations     validate + save annotations.json
GET  /api/task-hierarchy                  T15 controlled vocabulary
GET  /                                    static frontend (index.html)

Run:  python -m interfaces.web.app [--port 8765] [--host 127.0.0.1]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Literal

import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from domain.task_hierarchy import TaskHierarchy
from infrastructure.config.task_hierarchy import load_task_hierarchy
from infrastructure.acquisition.camera_sdk import scan_cameras
from infrastructure.config.acquisition import (
    CAMERA_SOURCE_TYPES, iter_camera_sources, load_config, read_base_dir, set_base_dir,
)
from infrastructure.acquisition.live_preview import latest_preview_path
from infrastructure.persistence.atomic_io import atomic_write_json, sha256_json
from infrastructure.runtime_paths import config_path, repository_root, runtime_dir, workspace_root
from application.review.session_metadata import DEFAULT_TEMPLATE, TASK_TYPES
from infrastructure.persistence import fs_browse
from application.acquisition.control import AcquisitionNotReady
from infrastructure.process.acquisition import _acquisition
from application.acquisition.preflight import camera_failure_summary, suggest_session_name
from infrastructure.acquisition.preflight import (
    config_cameras,
    preflight,
    preview_jpeg,
)
from infrastructure.video.frames import (
    FrameService,
    PreloadRegistry,
    clean_cache,
    reset_frame_cache,
    scan_cache,
)
from infrastructure.persistence.jobs import read_log_tail
from infrastructure.process.pipeline import _pipeline
from infrastructure.persistence.session_index import (
    SessionDataError,
    NoAlignment,
    SessionIndex,
    SessionNotFound,
)
from infrastructure.persistence.session_admin import (
    delete_session,
    empty_trash,
    restore_from_trash,
    session_summary,
    trash_entries,
)
from infrastructure.config.web_settings import DEFAULT_ROOT, WebSettings

STATIC_DIR = Path(__file__).parent / 'static'
REPO_ROOT = workspace_root()
DEFAULT_PORT = 8765
# Acquisition YAML files are discovered on every panel load so newly added
# configs appear without editing or restarting the Web application.
ACQ_CONFIG_DIR = config_path('acquisition')
WEB_LAUNCHER = REPO_ROOT / 'start_web_platform.bat'
ACQ_STOP_DIR = runtime_dir('state', 'acquisition')


def _scan_acquisition_configs() -> tuple[list[Path], list[dict]]:
    """Return valid acquisition configs and rejected YAML files.

    This checks structure/schema only; SDK and PLC availability remains the
    preflight's responsibility. The picker includes the acquisition root and examples.
    """
    from yaml import YAMLError

    try:
        directories = [ACQ_CONFIG_DIR]
        examples = ACQ_CONFIG_DIR / 'examples'
        if examples.is_dir():
            directories.append(examples)
        candidates = [p for directory in directories for p in directory.iterdir()
                      if p.is_file() and p.suffix.lower() in ('.yaml', '.yml')
                      and p.resolve().is_relative_to(ACQ_CONFIG_DIR.resolve())]
    except OSError as exc:
        return [], [{'path': str(ACQ_CONFIG_DIR), 'name': ACQ_CONFIG_DIR.name,
                     'errors': [f'无法扫描配置目录: {exc}']}]
    candidates.sort(key=lambda p: (p.name != 'default.yaml', p.name.casefold()))
    valid, rejected = [], []
    for path in candidates:
        try:
            load_config(path)
        except (OSError, ValueError, YAMLError) as exc:
            rejected.append({'path': str(path), 'name': path.name,
                             'errors': [str(exc)]})
        else:
            valid.append(path)
    return valid, rejected


def _acquisition_config_paths() -> list[Path]:
    return _scan_acquisition_configs()[0]
# Single-process deployment assumption (CODE_REVIEW_20260830 三.8): the
# preload registry and the JPEG LRU are module-level and only grow; with
# multiple create_app() instances the LRU keys on SessionIndex identity and
# would miss. Fine for the shipped one-server setup.
_PRELOAD_REGISTRY = PreloadRegistry()

VALID_STATUS = {'pending', 'approved', 'rejected'}


class AnnotationsIn(BaseModel):
    version: int = 1
    reviewed_by: str = ''
    reviewed_at: str = ''
    status: str = 'pending'
    reject_reason: str = ''
    trim: dict | None = None
    segments: list[dict] = []
    flags: list = []
    notes: str = ''


class BatchIn(BaseModel):
    cam: str
    rows: list[int] = []
    max_width: int = 480

    @field_validator('max_width')
    @classmethod
    def _clamp_max_width(cls, v: int) -> int:
        """Clamp to [32, 1280]: absurd values would upscale instead of
        downscale (resource abuse via a public endpoint)."""
        return min(1280, max(32, int(v)))

    @field_validator('rows')
    @classmethod
    def _limit_rows(cls, v: list[int]) -> list[int]:
        if len(v) > 512:
            raise ValueError('rows: at most 512 per request')
        return v


class RootIn(BaseModel):
    path: str
    sync_acquisition: bool = False


class AcqDirIn(BaseModel):
    base_dir: str
    sync_configs: bool = True


class PreflightIn(BaseModel):
    config: str
    reserve_minutes: float = Field(default=20, ge=0, le=240)
    session_name: str | None = None
    check_cameras: bool = True
    check_robot: bool = True
    target: Literal['disk', 'name'] | None = None


class AcqStartIn(BaseModel):
    config: str
    name: str | None = None
    reserve_minutes: float = Field(default=2, ge=1, le=240)


def _resolve_config(path: str) -> Path:
    """Acquisition config path, restricted to the repository's config/."""
    p = Path(path)
    if not p.is_absolute():
        p = REPO_ROOT / p
    try:
        p = p.resolve()
    except OSError as e:
        raise HTTPException(422, {'error': f'无法解析路径 {path!r}: {e}'})
    allowed = ACQ_CONFIG_DIR.resolve()
    if allowed not in p.parents or p.suffix.lower() not in ('.yaml', '.yml'):
        raise HTTPException(422, {
            'error': f'只允许 config/ 下的 YAML 配置，收到 {p}'})
    if not p.is_file():
        raise HTTPException(404, {'error': f'配置文件不存在: {p}'})
    return p


def create_app(index: SessionIndex | None = None,
               settings: WebSettings | None = None) -> FastAPI:
    settings = settings or WebSettings.load()
    index = index or SessionIndex(settings=settings)
    try:
        available = index.root.is_dir()
    except OSError:
        available = False
    if not available:
        # A saved root may be on an unmounted or inaccessible drive.
        DEFAULT_ROOT.mkdir(parents=True, exist_ok=True)
        index.set_root(DEFAULT_ROOT)
    frames = FrameService(index)
    hier: TaskHierarchy | None = None
    try:
        hier = load_task_hierarchy()
    except Exception:
        hier = None

    app = FastAPI(title='datacollection Web Platform', version='0.1.0')
    # Same-origin app (page + API both served from 127.0.0.1:<port>) — CORS is
    # not needed for the app itself; restrict to local origins instead of '*'.
    app.add_middleware(
        CORSMiddleware, allow_origins=[
            'http://127.0.0.1:8765', 'http://localhost:8765',
        ], allow_methods=['*'], allow_headers=['*'])

    # ------------------------------------------------------------- sessions
    @app.get('/api/sessions')
    def list_sessions():
        return {'sessions': index.list_sessions(), 'root': str(index.root)}

    # --------------------------------------------- data root / settings
    @app.get('/api/settings')
    def get_settings():
        return _root_info(index, settings)

    @app.put('/api/settings/root')
    def set_root(body: RootIn, request: Request):
        """Point the platform at another data folder (persisted).

        Preview warming uses pinned paths and stops scheduling on root switch.
        Other jobs must finish before switching."""
        with index.mutation_lock:
            busy = _busy_reason(index.root, include_preload=False)
            if busy:
                raise HTTPException(409, {
                    'busy': busy,
                    'message': '有后台任务正在运行，请等待完成后再切换数据目录：'
                               + '；'.join(busy)})
            previous = str(index.root)
            try:
                new_root = index.set_root(body.path)
            except ValueError as e:
                raise HTTPException(422, {'error': str(e)})
            reset_frame_cache()
            _PRELOAD_REGISTRY.reset()
            settings.remember(new_root)
            settings.save()
            applied = None
            if body.sync_acquisition:
                applied = _write_acquisition_base_dir(str(new_root), sync=True)
            out = _root_info(index, settings)
            out['previous'] = previous
            out['acquisition_applied'] = applied
            return out

    @app.get('/api/fs/drives')
    def fs_drives():
        return {'drives': fs_browse.list_drives()}

    @app.get('/api/fs/list')
    def fs_list(path: str, files: int = 0):
        try:
            return fs_browse.list_dir(path, include_files=bool(files))
        except ValueError as e:
            raise HTTPException(422, {'error': str(e)})

    @app.post('/api/fs/reveal')
    def fs_reveal(body: RootIn, request: Request):
        """Open a folder in the OS file manager (local clients only)."""
        if not _client_is_local(request):
            raise HTTPException(403, 'only local clients may open folders')
        try:
            fs_browse.reveal(body.path)
        except ValueError as e:
            raise HTTPException(422, {'error': str(e)})
        except OSError as e:
            raise HTTPException(500, f'无法打开资源管理器: {e}')
        return {'ok': True}

    @app.put('/api/settings/acquisition')
    def set_acquisition_dir(body: AcqDirIn):
        """Where NEW sessions are recorded (acquisition config ``base_dir``)."""
        value = _write_acquisition_base_dir(body.base_dir,
                                            sync=body.sync_configs)
        if value.get('error'):
            raise HTTPException(422, {'error': value['error']})
        return value

    @app.get('/api/settings/cache')
    def cache_scan():
        """Preview-cache usage per session (stale = session no longer exists)."""
        return scan_cache(index)

    @app.post('/api/settings/cache/clean')
    def cache_clean(body: dict):
        """Delete cached previews of sessions that are gone (confirm=True)."""
        try:
            return clean_cache(index, bool(body.get('confirm')))
        except ValueError as e:
            raise HTTPException(422, {'error': str(e)})

    # --------------------------------------------------- acquisition (T15 ext)
    # SDK previews and recording control. Every endpoint that would grab a
    # camera is refused while a recording runs: the rig has one set of devices
    # and the acquisition holds them exclusively.
    @app.get('/api/acquisition/configs')
    def acq_configs():
        out = []
        paths, rejected = _scan_acquisition_configs()
        for p in paths:
            info = config_cameras(p)
            try:
                mtime_ns = p.stat().st_mtime_ns
            except OSError:
                mtime_ns = 0
            out.append({'path': str(p), 'name': p.name, 'exists': p.is_file(),
                        'mtime_ns': mtime_ns,
                        'base_dir': info.get('base_dir'),
                        'cameras': info.get('cameras', []),
                        'errors': info.get('errors', [])})
        return {'configs': out, 'rejected_configs': rejected,
                'launcher': str(WEB_LAUNCHER) if WEB_LAUNCHER.exists() else None,
                'status': _acquisition.status(),
                'start_checks': True,
                'suggested_name': suggest_session_name()}

    @app.get('/api/acquisition/cameras')
    def acq_cameras(config: str):
        return config_cameras(_resolve_config(config))

    @app.post('/api/acquisition/cameras/scan')
    def acq_camera_scan():
        with _acquisition.hardware_access() as idle:
            if not idle:
                raise HTTPException(409, {
                    'busy_acquisition': True,
                    'message': '录制中：相机被采集进程占用，停止后才能扫描'})
            return scan_cameras()

    @app.get('/api/acquisition/cameras/preview')
    def acq_camera_preview(config: str, stream: str):
        try:
            sources = load_config(_resolve_config(config)).sources
            source = next((s for s in iter_camera_sources(sources)
                           if s.get('enabled') is not False
                           and s.get('type') in CAMERA_SOURCE_TYPES
                           and s.get('stream_id') == stream), None)
            if source is None:
                raise HTTPException(404, {'error': f'未找到启用的视频流 {stream}'})
            with _acquisition.hardware_access() as idle:
                if not idle:
                    raise HTTPException(409, {
                        'busy_acquisition': True,
                        'message': '录制中：相机被采集进程占用，停止后才能预览'})
                data, meta = preview_jpeg(source)
        except (RuntimeError, OSError, AttributeError, ValueError) as exc:
            detail = str(exc)
            raise HTTPException(422, {
                'error': detail, 'summary': camera_failure_summary(detail),
            }) from exc
        return Response(content=data, media_type='image/jpeg',
                        headers={'Cache-Control': 'no-store',
                                 'X-Camera-Size': f"{meta['width']}x{meta['height']}"})

    @app.get('/api/acquisition/live-preview')
    def acq_live_preview(stream: str):
        """Read the camera worker's latest JPEG without touching its SDK device."""
        job = _acquisition.current()
        if job is None or not job.is_running:
            raise HTTPException(409, {'message': '当前没有正在运行的采集'})
        if stream not in job.stream_ids or job.session_dir is None:
            raise HTTPException(404, {'message': f'未找到视频流 {stream}'})
        try:
            path = latest_preview_path(job.session_dir / stream)
            if path is None:
                return Response(status_code=204)
            data = path.read_bytes()
        except FileNotFoundError:
            return Response(status_code=204)
        except OSError as exc:
            raise HTTPException(503, {'message': f'无法读取实时画面: {exc}'}) from exc
        return Response(content=data, media_type='image/jpeg',
                        headers={'Cache-Control': 'no-store'})

    @app.post('/api/acquisition/preflight')
    def acq_preflight(body: PreflightIn):
        p = _resolve_config(body.config)
        try:
            if body.target:
                result = preflight(p, body.reserve_minutes, body.session_name, target=body.target)
            elif body.check_cameras or body.check_robot:
                with _acquisition.hardware_access() as idle:
                    if not idle:
                        raise HTTPException(409, {
                            'busy_acquisition': True,
                            'message': '已有录制在进行中'})
                    if body.check_cameras and body.check_robot:
                        result = _acquisition.check_hardware(
                            p, body.reserve_minutes, body.session_name)
                    else:
                        result = preflight(p, body.reserve_minutes, body.session_name,
                                           body.check_cameras, body.check_robot)
            else:
                result = preflight(p, body.reserve_minutes, body.session_name, False, False)
        except ValueError as e:
            raise HTTPException(422, {'error': str(e)}) from e
        result['fingerprint'] = sha256_json({
            'config': str(p.resolve()),
            'config_mtime_ns': p.stat().st_mtime_ns,
            'reserve_minutes': round(float(body.reserve_minutes), 3),
            'session_name': body.session_name or '',
        })
        return result

    @app.post('/api/acquisition/start')
    def acq_start(body: AcqStartIn):
        if _acquisition.running():
            raise HTTPException(409, {
                'busy_acquisition': True,
                'message': '已有录制在进行中，先停止再开始新的录制'})
        p = _resolve_config(body.config)
        try:
            return _acquisition.start(
                p, body.name, runtime_dir('logs', 'acquisition'), ACQ_STOP_DIR, body.reserve_minutes)
        except AcquisitionNotReady as e:
            ads = next((c for c in e.report['checks']
                        if c.get('code') == 'ads_unavailable'), None)
            raise HTTPException(503 if ads else 422, {
                'message': str(e), 'error': ads['detail'] if ads else str(e),
                'code': 'ads_unavailable' if ads else 'acquisition_not_ready',
                'preflight': e.report,
            }) from e
        except ValueError as e:
            raise HTTPException(422, {'error': str(e)})
        except OSError as e:
            raise HTTPException(500, {'error': f'启动采集进程失败: {e}'})

    @app.post('/api/acquisition/stop')
    def acq_stop():
        job = _acquisition.current()
        if job is None or not job.is_running:
            return {'state': 'idle', 'status': _acquisition.status()}
        result = job.request_stop()
        return {**result, 'status': _acquisition.status()}

    @app.post('/api/acquisition/kill')
    def acq_kill():
        """Emergency: not a graceful stop (data tail may be incomplete)."""
        job = _acquisition.current()
        if job is None or not job.is_running:
            return {'state': 'idle', 'status': _acquisition.status()}
        return job.kill()

    @app.get('/api/acquisition/status')
    def acq_status():
        return _acquisition.status()

    @app.get('/api/acquisition/log')
    def acq_log():
        job = _acquisition.current()
        if job is None:
            return Response(content='', media_type='text/plain; charset=utf-8')
        try:
            data = read_log_tail(job.log_path)
        except OSError:
            data = ''
        return Response(content=data, media_type='text/plain; charset=utf-8')

    @app.get('/api/sessions/{name}')
    def session_info(name: str):
        try:
            return index.session_info(name)
        except SessionNotFound as e:
            raise HTTPException(404, str(e))

    # ------------------------------------------------------------ alignment
    @app.get('/api/sessions/{name}/alignment')
    def alignment(name: str, stride: int | None = None, points: int = 2000):
        try:
            return index.motion(name, stride, points)
        except (SessionNotFound, NoAlignment) as e:
            raise HTTPException(404, str(e))

    @app.post('/api/sessions/{name}/align')
    def align_session(name: str):
        """Start on-demand alignment generation (async; idempotent).

        Preconditions (robot data, anchor metadata) are checked synchronously
        so the frontend gets an immediate 422; the heavy computation runs in
        a background thread and progress is polled via
        ``GET /api/sessions/{name}/align/status``.
        """
        from infrastructure.process.auto_alignment import start_alignment
        try:
            return start_alignment(index, name)
        except SessionNotFound as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(422, {'error': str(e)})

    @app.get('/api/sessions/{name}/align/status')
    def align_status(name: str):
        from infrastructure.process.auto_alignment import alignment_status
        try:
            return alignment_status(index.session_dir(name))
        except SessionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc

    # --------------------------------------------------------- row status
    @app.get('/api/sessions/{name}/row/{row}')
    def row_status(name: str, row: int):
        try:
            return index.row_status(name, row)
        except SessionNotFound as e:
            raise HTTPException(404, str(e))
        except NoAlignment as e:
            raise HTTPException(404, str(e))
        except IndexError as e:
            raise HTTPException(404, str(e))

    # --------------------------------------------------------------- frames
    @app.get('/api/sessions/{name}/frames/{cam}/{row}')
    def frame(name: str, cam: str, row: int, max_width: int = 960):
        max_width = min(1280, max(32, int(max_width)))   # clamp (see BatchIn)
        try:
            data = frames.jpeg(name, cam, row, max_width)
        except (SessionNotFound, NoAlignment) as e:
            raise HTTPException(404, str(e))
        except (IndexError, FileNotFoundError, ValueError) as e:
            raise HTTPException(404, str(e))
        return Response(content=data, media_type='image/jpeg',
                        headers={'Cache-Control': 'no-cache'})

    @app.post('/api/sessions/{name}/frames/batch')
    def frames_batch(name: str, body: BatchIn):
        """base64 JSON batch — kept for compatibility with older tests only;
        the web player uses /frames/batch-bin (三.7)."""
        try:
            if body.cam not in index.camera_columns(name):
                raise HTTPException(404, f'unknown camera {body.cam!r}')
            images = frames.batch(name, body.cam, body.rows, body.max_width)
        except (SessionNotFound, NoAlignment) as e:
            raise HTTPException(404, str(e))
        return {'images': images}

    @app.post('/api/sessions/{name}/frames/batch-bin')
    def frames_batch_bin(name: str, body: BatchIn):
        """Binary frame batch (see FrameService.batch_bin) for the web
        player's preload/critical fetches — no base64/JSON on the main
        thread."""
        try:
            if body.cam not in index.camera_columns(name):
                raise HTTPException(404, f'unknown camera {body.cam!r}')
            data = frames.batch_bin(name, body.cam, body.rows, body.max_width)
        except (SessionNotFound, NoAlignment) as e:
            raise HTTPException(404, str(e))
        return Response(content=data,
                        media_type='application/octet-stream')

    # ------------------------------------------------- session delete / trash
    @app.get('/api/sessions/{name}/delete-preview')
    def session_delete_preview(name: str):
        """Size + content of a session: what the delete confirmation shows."""
        try:
            return session_summary(index, name)
        except SessionNotFound as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(422, {'error': str(e)})

    @app.post('/api/sessions/{name}/delete')
    def session_delete(name: str, mode: str = 'trash', confirm: bool = False):
        """Delete a session. Default mode=trash (recoverable, same-volume move);
        mode=permanent frees the space immediately and cannot be undone."""
        if mode not in ('trash', 'permanent'):
            raise HTTPException(422, {'error': f'unknown mode {mode!r}'})
        with index.mutation_lock:
            busy = _busy_reason(index.root, preload_session=name)
            if busy:
                raise HTTPException(409, {'busy': busy,
                                          'message': '有后台任务在运行：'
                                                     + '；'.join(busy)})
            try:
                return delete_session(index, name, permanent=(mode == 'permanent'),
                                     confirm=confirm)
            except SessionNotFound as e:
                raise HTTPException(404, str(e))
            except ValueError as e:
                raise HTTPException(422, {'error': str(e)})
            except OSError as e:
                raise HTTPException(500, {'error': f'删除失败: {e}'})

    @app.get('/api/trash')
    def trash_list():
        return trash_entries(index)

    @app.post('/api/trash/restore')
    def trash_restore(body: dict):
        try:
            return restore_from_trash(index, str(body.get('entry', '')))
        except ValueError as e:
            raise HTTPException(422, {'error': str(e)})
        except OSError as e:
            raise HTTPException(500, {'error': f'恢复失败: {e}'})

    @app.post('/api/trash/empty')
    def trash_empty(body: dict):
        try:
            return empty_trash(index, bool(body.get('confirm')))
        except ValueError as e:
            raise HTTPException(422, {'error': str(e)})

    # ------------------------------------------------------- whole-session
    @app.post('/api/sessions/{name}/preload')
    def preload_session(name: str):
        """Start background whole-session preview preload (idempotent);
        progress via GET /api/sessions/{name}/preload/status. Encoded JPEGs
        land in var/cache/web_preview, so the session only needs encoding once."""
        try:
            with index.mutation_lock:
                return _PRELOAD_REGISTRY.start(frames, name)
        except (SessionNotFound, NoAlignment) as e:
            raise HTTPException(404, str(e))

    @app.get('/api/sessions/{name}/preload/status')
    def preload_status(name: str):
        return _PRELOAD_REGISTRY.status(name)

    # ----------------------------------------------------- pipeline (verify /
    # build / video — run the CLI tools as background subprocess jobs)
    @app.post('/api/sessions/{name}/pipeline/{kind}')
    def pipeline_start(name: str, kind: str,
                       confirm: bool = False, force: bool = False):
        try:
            session_dir = index.session_dir(name)
        except SessionNotFound as e:
            raise HTTPException(404, str(e))
        if _acquisition.running() and not force:
            # verify/build/video compete for disk and CPU with the recording
            st = _acquisition.status()
            raise HTTPException(409, {
                'warning': True,
                'message': f'数据采集正在进行（{st.get("session")}）：'
                           f'同时跑流水线会抢占磁盘和 CPU，可能影响录制帧率。'
                           f'确认继续？'})
        acq_note = ' [录制中]' if _acquisition.running() else ''
        if kind == 'verify':
            if index.session_info(name)['sdk_capture']:
                from infrastructure.persistence.alignment_workspace import create_alignment_adjuster

                path = index.alignment_path(name).parent / 'quality.json'
                if not path.is_file():
                    path = create_alignment_adjuster(session_dir).materialize_auto() / 'quality.json'
                return {'status': 'done', 'quality': json.loads(path.read_text(encoding='utf-8'))}
            return _pipeline.start('verify', '验证对齐' + acq_note,
                                   ['interfaces.cli.verify_alignment', '--session', str(session_dir)],
                                   data_root=index.root, session=session_dir)
        if kind in ('build', 'video'):
            from infrastructure.persistence.annotations import AnnotationRepository

            try:
                document, _ = AnnotationRepository(session_dir).read_or_migrate(write=False)
            except (OSError, ValueError) as exc:
                raise HTTPException(422, str(exc)) from exc
            if kind == 'build':
                if document is None or document.status != 'approved':
                    raise HTTPException(422, '正式构建需要审核通过的会话')
                return start_versioned_pipeline(name, 'episodes')
            if not confirm and not (document and (document.trim or document.kept_ranges
                                                   or document.excluded_ranges)):
                raise HTTPException(409, {'warning': True,
                                          'message': '当前会话未设置裁剪范围，确认导出整段预览？'})
            return _pipeline.start('video', '导出对齐预览' + acq_note,
                                   ['infrastructure.video.images_to_video', '--session',
                                    str(session_dir), '--timestamp-overlay'],
                                   data_root=index.root, session=session_dir)
        raise HTTPException(404, f'unknown pipeline kind {kind!r}')

    @app.post('/api/v1/sessions/{name}/pipeline/{kind}', status_code=202)
    def start_versioned_pipeline(name: str, kind: str, fps: int | None = None,
                                 chunk_steps: int | None = None):
        from infrastructure.config.profiles import build_effective_profile
        from infrastructure.version import detect_code_version
        from infrastructure.persistence.input_snapshot import operation_key

        if kind not in ('episodes', 'export'):
            raise HTTPException(404, 'unknown pipeline kind')
        if fps is not None and not 1 <= fps <= 240:
            raise HTTPException(422, 'invalid fps')
        if chunk_steps is not None and not 1 <= chunk_steps <= 600:
            raise HTTPException(422, 'invalid chunk_steps')
        try:
            session = index.session_dir(name)
        except (FileNotFoundError, ValueError) as exc:
            raise HTTPException(404, str(exc)) from exc
        if _acquisition.running():
            raise HTTPException(409, '录制中无法启动版本化流水线')
        command = ['episode', 'build'] if kind == 'episodes' else ['export', 'run']
        argv = ['interfaces.cli', *command, '--session', str(session)]
        if fps is not None:
            argv += ['--fps', str(fps)]
        if chunk_steps is not None:
            argv += ['--chunk-steps', str(chunk_steps)]
        profile = build_effective_profile()
        key = operation_key(session, kind, {'fps': fps, 'chunk_steps': chunk_steps},
                            config_hash=profile.hash, code_version=detect_code_version())
        return _pipeline.start(kind, kind, argv, data_root=index.root, session=session,
                               idempotency_key=key, config_hash=profile.hash)

    @app.get('/api/pipeline/{job_id}/status')
    def pipeline_status(job_id: str):
        st = _pipeline.status(job_id, data_root=index.root)
        if st is None:
            raise HTTPException(404, f'unknown job {job_id}')
        return st

    @app.get('/api/pipeline/{job_id}/log')
    def pipeline_log(job_id: str):
        text = _pipeline.log_tail(job_id, data_root=index.root)
        if text is None:
            raise HTTPException(404, f'unknown job {job_id}')
        return Response(content=text, media_type='text/plain; charset=utf-8')

    @app.post('/api/pipeline/{job_id}/cancel', status_code=202)
    def pipeline_cancel(job_id: str):
        if not _pipeline.cancel(job_id, data_root=index.root):
            raise HTTPException(409, 'job cannot be cancelled')
        return {'id': job_id, 'cancel_requested': True}

    # ---------------------------------------------- session metadata (T8 form)
    @app.get('/api/sessions/{name}/meta')
    def session_meta_get(name: str):
        try:
            session_dir = index.session_dir(name)
        except SessionNotFound as e:
            raise HTTPException(404, str(e))
        p = session_dir / 'session_meta.json'
        if p.exists():
            meta = json.loads(p.read_text(encoding='utf-8'))
            return {k: meta.get(k, v) for k, v in DEFAULT_TEMPLATE.items()}
        return dict(DEFAULT_TEMPLATE)

    @app.put('/api/sessions/{name}/meta')
    def session_meta_put(name: str, body: dict):
        try:
            session_dir = index.session_dir(name)
        except SessionNotFound as e:
            raise HTTPException(404, str(e))
        problems = []
        meta = dict(DEFAULT_TEMPLATE)
        for k in DEFAULT_TEMPLATE:
            if k in body:
                meta[k] = body[k]
        if not isinstance(meta['task_type'], str) or meta['task_type'] not in TASK_TYPES:
            problems.append(f"task_type must be one of {TASK_TYPES}")
        for k in ('session_name', 'task_instruction', 'operator', 'organ_model',
                  'camera_calibration', 'notes'):
            if not isinstance(meta[k], str):
                problems.append(f'{k} must be a string')
        if not isinstance(meta['subtask_sequence'], list):
            problems.append('subtask_sequence must be a list')
        if not isinstance(meta['instruments'], dict):
            problems.append('instruments must be a dict')
        if problems:
            raise HTTPException(422, {'errors': problems})
        out = session_dir / 'session_meta.json'
        with index.mutation_lock:
            atomic_write_json(out, meta)
        return {'ok': True, 'saved': meta}

    # ---------------------------------------------------------- annotations
    @app.get('/api/sessions/{name}/annotations')
    def get_annotations(name: str):
        try:
            return index.read_annotations(name)
        except SessionNotFound as e:
            raise HTTPException(404, str(e))
        except SessionDataError as e:
            raise HTTPException(409, str(e))

    @app.put('/api/sessions/{name}/annotations')
    def put_annotations(name: str, body: AnnotationsIn):
        ann = body.model_dump()
        # PyQt5 parity: reviewed_by / reviewed_at generated at save time with
        # identical formatting (os username, local-time ISO seconds).
        if not ann.get('reviewed_by'):
            ann['reviewed_by'] = _os_user()
        if not ann.get('reviewed_at'):
            ann['reviewed_at'] = _local_iso_seconds()
        if ann['status'] == 'rejected' and not ann.get('reject_reason'):
            ann['reject_reason'] = 'rejected in review'
        with index.mutation_lock:
            try:
                session_dir = index.session_dir(name)
            except SessionNotFound as e:
                raise HTTPException(404, str(e))
            if (index.session_info(name)['sdk_capture']
                    or (session_dir / 'annotations' / 'annotations.json').is_file()):
                raise HTTPException(409, '此会话已使用纳秒标注，请在“校正与标注”中保存')
            problems = _validate_annotations(body, index, hier, name)
            if problems:
                raise HTTPException(422, {'errors': problems})
            try:
                index.read_manifest()
                index.write_annotations(name, ann)
                index.update_manifest(name, ann['status'], ann['reviewed_at'])
            except SessionDataError as e:
                raise HTTPException(409, str(e))
            except OSError as e:
                raise HTTPException(500, f'write failed: {e}')
        return {'ok': True, 'saved': ann}

    @app.get('/api/review/queue')
    def review_queue():
        try:
            return index.review_queue()
        except SessionDataError as e:
            raise HTTPException(409, str(e))

    @app.get('/api/review/manifest')
    def review_manifest():
        try:
            return index.read_manifest()
        except SessionDataError as e:
            raise HTTPException(409, str(e))

    # ------------------------------------------------------- task hierarchy
    @app.get('/api/task-hierarchy')
    def task_hierarchy():
        if hier is None:
            raise HTTPException(503, 'task_hierarchy.yaml missing/unreadable')
        return {
            'version': hier.version,
            'status': hier.status,
            'placeholder': hier.is_placeholder(),
            'levels': hier.levels,
            'all_paths': hier.all_paths(),
            'labels': {'/'.join(p): hier.label_for_path(p) for p in hier.all_paths()},
        }

    # ---------------------------------------------------------------- v1 API
    # Plan P2-01/P3-09: new routers are mounted side-by-side with the legacy
    # /api routes (adapters), never replacing them in the same step.
    try:
        from interfaces.web.routers import register_v1_routers
        register_v1_routers(app, index)
    except Exception as exc:  # noqa: BLE001 - legacy platform must still boot
        import logging
        logging.getLogger(__name__).warning('v1 routers not mounted: %s', exc)

    # ---------------------------------------------------------------- static
    if STATIC_DIR.is_dir():
        app.mount('/', StaticFiles(directory=str(STATIC_DIR), html=True),
                  name='static')

    return app


def _busy_reason(data_root: Path | None = None, *, include_preload: bool = True,
                 preload_session: str | None = None) -> list[str]:
    """Background work that must not see its inputs move or disappear."""
    from infrastructure.process.auto_alignment import running_alignments

    busy = ([f'预加载: {s}' for s in _PRELOAD_REGISTRY.running()
             if preload_session is None or s == preload_session] if include_preload else [])
    busy.extend(f'自动对齐: {session.name}' for session in
                running_alignments(data_root))
    busy += [f'{j["label"]} ({j["id"]})' for j in _pipeline.running_jobs(data_root=data_root)]
    if _acquisition.running():
        st = _acquisition.status()
        busy.append(f'数据采集: {st.get("session")} ({st.get("id")})')
    return busy


def _os_user() -> str:
    """Same as review.review_session.os_user (USERNAME/USER env)."""
    import os
    return os.environ.get('USERNAME') or os.environ.get('USER') or ''


def _root_info(index: SessionIndex, settings: WebSettings) -> dict:
    """Everything the picker UI needs about the ACTIVE data root."""
    return {
        'root': str(index.root),
        'exists': index.root.is_dir(),
        'writable': fs_browse.is_writable(index.root),
        'cache_dir': str(index.preview_root),
        'log_dir': str(index.log_root),
        'disk': fs_browse.disk_usage(index.root),
        'n_sessions': len(index.list_sessions()),
        'recent_roots': settings.existing_recent(),
        'acquisition': _acquisition_info(),
    }


def _acquisition_info() -> dict:
    """Acquisition output dirs (where NEW sessions get recorded)."""
    configs = []
    for p in _acquisition_config_paths():
        configs.append({'path': str(p), 'exists': p.exists(),
                        'base_dir': read_base_dir(p) if p.exists() else None})
    primary = next((c['base_dir'] for c in configs if c['base_dir']), None)
    return {'base_dir': primary, 'configs': configs,
            'launcher': str(WEB_LAUNCHER) if WEB_LAUNCHER.exists() else None,
            'in_sync': len({c['base_dir'] for c in configs}) == 1}


def _write_acquisition_base_dir(base_dir: str, sync: bool) -> dict:
    """Write ``base_dir`` into the acquisition configs (comment-preserving).

    Relative values are resolved against the repo root, because the
    acquisition process resolves them against its CWD (the launchers cd to the
    repo root) and a stored absolute path keeps working either way.
    """
    raw = (base_dir or '').strip().strip('"')
    if not raw:
        return {'error': '采集输出目录不能为空'}
    if repository_root() is None:
        return {'error': '普通安装中的内置采集配置是只读模板，不能修改；'
                         '请在源码运行目录中维护可写配置'}
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = REPO_ROOT / p
    try:
        p = p.resolve()
    except OSError as e:
        return {'error': f'无法解析路径 {raw!r}: {e}'}
    created = False
    if not p.is_dir():
        try:
            p.mkdir(parents=True, exist_ok=True)
            created = True
        except OSError as e:
            return {'error': f'目录不存在且无法创建: {p} ({e})'}
    written, failed = [], []
    available = _acquisition_config_paths()
    targets = available if sync else available[:1]
    if not targets:
        failed.append({'path': str(ACQ_CONFIG_DIR),
                       'error': '没有通过校验的采集配置'})
    for cfg in targets:
        if not cfg.exists():
            failed.append({'path': str(cfg), 'error': '配置文件不存在'})
            continue
        try:
            set_base_dir(cfg, str(p))
            written.append(str(cfg))
        except (OSError, ValueError, yaml.YAMLError) as e:
            failed.append({'path': str(cfg), 'error': str(e)})
    return {'base_dir': str(p), 'created': created, 'written': written,
            'failed': failed, 'acquisition': _acquisition_info()}


def _client_is_local(request: Request) -> bool:
    """Guard for the endpoint that opens OS windows (see /api/fs/reveal).

    The platform is a single-user tool; this only blocks a public address from
    spawning Explorer windows, it is not authentication.
    """
    import ipaddress
    host = request.client.host if request.client else ''
    if host in ('', 'testclient'):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


def _local_iso_seconds() -> str:
    """PyQt5 parity: local time, UTC offset, seconds precision."""
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')


def _validate_annotations(body: AnnotationsIn, index: SessionIndex,
                          hier: TaskHierarchy | None, name: str) -> list[str]:
    """Replicate the PyQt5 review tool's invariants + T15 segment checks."""
    problems: list[str] = []
    if body.status not in VALID_STATUS:
        problems.append(f'status must be one of {sorted(VALID_STATUS)}')
    if body.status == 'rejected' and not body.reject_reason:
        problems.append('reject_reason required when status=rejected')
    try:
        n = len(index.alignment(name))
    except NoAlignment:
        return problems + ['no alignment table for this session']
    if body.trim is not None:
        tr = body.trim
        if not isinstance(tr, dict) or not all(k in tr for k in ('start_row', 'end_row')):
            problems.append('trim must have start_row and end_row')
        else:
            s0, s1 = tr.get('start_row'), tr.get('end_row')
            if not (isinstance(s0, int) and isinstance(s1, int)):
                problems.append('trim rows must be ints')
            elif not (0 <= s0 <= s1 < n):
                problems.append(f'trim [{s0}, {s1}] out of range [0, {n})')
    if body.segments:
        if hier is None:
            # vocab missing/corrupt: never silently accept unvalidated segments
            raise HTTPException(
                503, 'task_hierarchy.yaml unavailable — segment validation '
                     'cannot run; fix or restore the vocabulary file')
        problems.extend(f'segments: {p}' for p in hier.validate_segments(body.segments))
        for i, seg in enumerate(body.segments):
            for key in ('start_row', 'end_row'):
                v = seg.get(key)
                if isinstance(v, int) and not (0 <= v < n):
                    problems.append(f'segments[{i}].{key} {v} out of range [0, {n})')
    return problems


def main() -> None:
    import logging
    import os

    import uvicorn

    from infrastructure.config.service_logging import UVICORN_LOG_CONFIG, configure_logging

    logger = logging.getLogger(__name__)
    log_path = configure_logging()
    logger.info('Web service starting (pid=%s, log=%s)', os.getpid(), log_path)
    try:
        parser = argparse.ArgumentParser(description='datacollection Web platform (T15 v0)')
        parser.add_argument('--host', default='127.0.0.1')
        parser.add_argument('--port', type=int, default=DEFAULT_PORT)
        args = parser.parse_args()

        app = create_app()
        logger.info('datacollection Web platform: http://%s:%s', args.host, args.port)
        uvicorn.run(app, host=args.host, port=args.port, log_level='info',
                    log_config=dict(UVICORN_LOG_CONFIG))
    except KeyboardInterrupt:
        logger.info('Web service stopped by Ctrl+C')
        return
    except Exception:
        logger.exception('Web service terminated unexpectedly')
        raise
    logger.info('Web service stopped normally')


if __name__ == '__main__':
    main()
