"""Session data access layer for the Web platform (T15 v0).

Reads session layout / alignment tables / annotations from disk using the
canonical datacollection layout helpers, with lightweight caching. All paths are
resolved relative to the repo ``sessions/`` root and validated (no path
traversal).
"""
from __future__ import annotations

import json
import os
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from infrastructure import runtime_paths
from threading import RLock

import numpy as np
import pandas as pd

from infrastructure.persistence import session_layout as sl
from infrastructure.persistence.session_reader import load_session_json
from domain.alignment.columns import stream_column
from infrastructure.persistence.alignment_revisions import RevisionStore
from domain.constants import ARMS, CAMERA_ORDER, FILENAME_COLS
from infrastructure.persistence.atomic_io import atomic_write_json
from infrastructure.config.web_settings import (
    DEFAULT_ROOT,
    WebSettings,
)
from infrastructure.persistence.session_detect import alignment_location, looks_like_session

SESSIONS_ROOT = DEFAULT_ROOT
_ALIGNMENT_CACHE_LIMIT = 4

DEFAULT_ANNOTATIONS = {
    'version': 1,
    'reviewed_by': '',
    'reviewed_at': '',
    'status': 'pending',
    'reject_reason': '',
    'trim': None,
    'segments': [],
    'flags': [],
    'notes': '',
}


def _safe_name(name: str) -> str:
    """Reject path separators / traversal in session names."""
    base = os.path.basename(name)
    if base != name or base in ('', '.', '..') or any(c in name for c in '/\\:'):
        raise ValueError(f'invalid session name: {name!r}')
    return base


def _is_hidden(name: str) -> bool:
    """Our own data-root-side dirs (_web_preview/_web_logs) and dot folders."""
    return name.startswith('_') or name.startswith('.')


def row_count(csv_path: Path) -> int:
    """Data rows of an alignment CSV without parsing it.

    Counting newlines is ~10x faster than pandas on a 190-column / 94k-row
    table and (unlike a parse) costs no memory; the session listing only needs
    the count. A file whose last line has no trailing newline loses one.
    """
    count = 0
    last = b''
    with open(csv_path, 'rb') as f:
        while chunk := f.read(1 << 20):
            count += chunk.count(b'\n')
            last = chunk[-1:]
    if last != b'\n':
        count += 1                     # unterminated final line
    return max(0, count - 1)            # minus the header


class SessionNotFound(FileNotFoundError):
    pass


class NoAlignment(FileNotFoundError):
    pass


class SessionDataError(ValueError):
    """A session or review file exists but cannot be read as expected."""


def _read_json_object(path: Path, default: dict) -> dict:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        raise SessionDataError(f'Could not read {path}: {exc}') from exc
    if not isinstance(data, dict):
        raise SessionDataError(f'Expected a JSON object in {path}')
    return data


@dataclass(frozen=True)
class FrameGrid:
    session_dir: Path
    grid_path: Path
    fingerprint: tuple[int, int, int]
    columns: dict[str, str]
    rows: pd.DataFrame

    def filename(self, camera: str, row: int) -> str:
        column = self.columns.get(camera)
        if column is None:
            raise ValueError(f'unknown camera: {camera}')
        if column not in self.rows:
            raise FileNotFoundError(f'{self.session_dir.name}/{camera}: no {column} column')
        if not 0 <= row < len(self.rows):
            raise IndexError(f'row {row} out of range [0, {len(self.rows)})')
        name = self.rows[column].iat[row]
        if not isinstance(name, str) or not name:
            raise FileNotFoundError(f'{self.session_dir.name}/{camera}: no frame at row {row}')
        if _safe_name(name) != name:
            raise ValueError(f'unsafe filename {name!r}')
        return name


class SessionIndex:
    """Per-process session discovery + cached alignment access.

    The data root is mutable at runtime (``set_root``): the operator can point
    the platform at any folder holding sessions, which is what makes browsing
    an external/archive disk possible. Every cache keyed on the root is
    dropped on a switch (callers must also clear the frame-JPEG LRU, see
    ``infrastructure.video.frames.reset_frame_cache``).
    """

    def __init__(self, sessions_root: Path | None = None,
                 settings: WebSettings | None = None):
        self.settings = settings
        if sessions_root is None and settings is not None:
            sessions_root = Path(settings.sessions_root)
        self.root = Path(sessions_root) if sessions_root else SESSIONS_ROOT
        self.mutation_lock = RLock()
        self._align_cache: OrderedDict[Path, tuple[Path, tuple[int, int, int], pd.DataFrame]] = OrderedDict()
        self._align_cache_lock = RLock()

    # ------------------------------------------------------------------ root
    def set_root(self, path: str | Path) -> Path:
        """Point the index at another data folder (must exist / be a dir)."""
        p = Path(path).expanduser()
        try:
            p = p.resolve()
        except OSError as e:
            raise ValueError(f'无法解析路径 {path!r}: {e}') from e
        if not p.is_dir():
            raise ValueError(f'目录不存在或不是文件夹: {p}')
        self.root = p
        with self._align_cache_lock:
            self._align_cache.clear()
        return p

    @property
    def preview_root(self) -> Path:
        """JPEG preview cache for this data root."""
        return runtime_paths.preview_cache_dir(self.root)

    @property
    def log_root(self) -> Path:
        """Pipeline job logs for this data root."""
        return runtime_paths.job_log_dir(self.root, 'pipeline')

    # ------------------------------------------------------------------ paths
    def session_dir(self, name: str, *, root: Path | None = None) -> Path:
        name = _safe_name(name)
        root = (self.root if root is None else root).resolve()
        d = (root / name).resolve()
        if not d.is_relative_to(root) or not d.is_dir():
            raise SessionNotFound(f'session not found: {d}')
        return d

    def list_sessions(self) -> list[dict]:
        out = []
        if not self.root.is_dir():
            return out
        for d in sorted(self.root.iterdir()):
            if not d.is_dir() or _is_hidden(d.name):
                continue        # skip _web_preview / _web_logs / .dot dirs
            if not looks_like_session(d):
                continue        # arbitrary folders are not sessions
            try:
                info = self.session_info(d.name)
            except (NoAlignment, OSError):
                continue
            out.append(info)
        return out

    def session_info(self, name: str) -> dict:
        d = self.session_dir(name)
        align_path = self.alignment_path(name)
        metadata = load_session_json(d)
        capture = metadata.get('capture_streams') or []
        cameras = [entry['stream_id'] for entry in capture] if capture else CAMERA_ORDER
        annotation_error = None
        try:
            annotations = self.read_annotations(d.name)
        except SessionDataError as exc:
            annotations = dict(DEFAULT_ANNOTATIONS)
            annotation_error = str(exc)
        annotation_revision = 0
        v2_path = d / 'annotations' / 'annotations.json'
        if v2_path.is_file():
            from infrastructure.persistence.annotations import AnnotationRepository

            try:
                document = AnnotationRepository(d).read()
            except (OSError, ValueError, KeyError):
                document = None
            if document:
                annotations = dict(DEFAULT_ANNOTATIONS, status=document.status,
                                   reviewed_by=document.reviewed_by,
                                   reviewed_at=document.reviewed_at)
                annotation_revision = document.revision
        store = RevisionStore(d)
        revision = store.current_revision()
        quality = store.read_quality(revision) if revision else {}
        from infrastructure.persistence.lineage import read_stale

        info = {
            'name': d.name,
            'has_alignment': align_path.is_file(),
            'n_rows': 0,
            'cameras': {c: (d / c).is_dir() for c in cameras},
            'sdk_capture': bool(capture),
            'fps': (metadata.get('capture_processing') or {}).get('alignment_fps', 30),
            'annotations': annotations,
            'alignment_revision': revision,
            'annotation_revision': annotation_revision,
            'alignment_quality_ok': bool(quality.get('ok', True)),
            'stale': read_stale(d),
        }
        if annotation_error:
            info['annotation_error'] = annotation_error
        if align_path.is_file():
            # count rows instead of parsing: listing a root parses EVERY
            # alignment CSV with pandas otherwise (~0.3 s and a ~140 MB frame
            # per 94k-row session, kept alive by _align_cache)
            info['n_rows'] = row_count(align_path)
        return info

    # ------------------------------------------------------------- alignment
    def alignment_path(self, name: str) -> Path:
        d = self.session_dir(name)
        return self._alignment_path(d, load_session_json(d).get('capture_streams'))

    @staticmethod
    def _alignment_path(d: Path, capture) -> Path:
        # Unified legacy/versioned detection (see infrastructure.persistence.session_detect):
        # the picker, the sidebar and the delete preview must agree.
        location = alignment_location(d)
        if location is not None:
            return location
        return sl.alignment_path(d)

    def camera_columns(self, name: str) -> dict[str, str]:
        return self._camera_columns(load_session_json(self.session_dir(name)).get('capture_streams'))

    @staticmethod
    def _camera_columns(capture) -> dict[str, str]:
        if not capture:
            return FILENAME_COLS
        return {sid: stream_column(sid, 'filename')
                for sid in (entry['stream_id'] for entry in capture)
                if _safe_name(sid) == sid}

    def alignment(self, name: str) -> pd.DataFrame:
        """Alignment table for a session (cached; invalidated on mtime change)."""
        return self.frame_grid(name).rows

    def _read_alignment(self, session: Path, path: Path) -> tuple[tuple[int, int, int], pd.DataFrame]:
        try:
            with path.open('rb') as source:
                stat = os.fstat(source.fileno())
                fingerprint = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
                with self._align_cache_lock:
                    hit = self._align_cache.get(session)
                    if hit is not None and hit[:2] == (path, fingerprint):
                        self._align_cache.move_to_end(session)
                        return fingerprint, hit[2]
                rows = pd.read_csv(source)
        except FileNotFoundError as exc:
            raise NoAlignment(f'no alignment table: {path}') from exc
        except (pd.errors.EmptyDataError, pd.errors.ParserError, UnicodeError) as exc:
            raise NoAlignment(f'unreadable alignment table: {path}: {exc}') from exc
        if rows.empty:
            raise NoAlignment(f'alignment table contains no rows: {path}')
        with self._align_cache_lock:
            self._align_cache[session] = (path, fingerprint, rows)
            self._align_cache.move_to_end(session)
            if len(self._align_cache) > _ALIGNMENT_CACHE_LIMIT:
                self._align_cache.popitem(last=False)
        return fingerprint, rows

    def frame_grid(self, name: str, *, root: Path | None = None) -> FrameGrid:
        session = self.session_dir(name, root=root)
        capture = load_session_json(session).get('capture_streams')
        path = self._alignment_path(session, capture)
        fingerprint, rows = self._read_alignment(session, path)
        return FrameGrid(session, path, fingerprint, self._camera_columns(capture), rows)

    def frame_filename(self, name: str, cam: str, row: int) -> str:
        return self.frame_grid(name).filename(cam, row)

    def invalidate(self, name: str) -> None:
        """Drop cached alignment data for one session (after regeneration)."""
        self.invalidate_path((self.root / _safe_name(name)).resolve())

    def invalidate_path(self, session: Path) -> None:
        with self._align_cache_lock:
            self._align_cache.pop(session, None)

    # ------------------------------------------------------- row status
    def row_status(self, name: str, row: int) -> dict:
        """Per-arm robot status snapshot for one alignment row.

        NaN fields (pose-invalid rows) become None. Includes the instrument
        label via datacollection's instrument table.
        """
        from domain.instruments import instrument_label
        df = self.alignment(name)
        if not 0 <= row < len(df):
            raise IndexError(f'row {row} out of range [0, {len(df)})')
        r = df.iloc[row]
        prev = df.iloc[row - 1] if row > 0 else None

        def g(col: str):
            v = r.get(col)
            if v is None:
                return None
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            return None if f != f else round(f, 4)  # NaN -> None

        arms: dict[str, dict] = {}
        for a in ARMS:
            pre = f'arm{a}_'
            pos = [g(pre + c) for c in ('position_x', 'position_y', 'position_z')]
            scope = [g(pre + c) for c in ('scope_position_x', 'scope_position_y',
                                          'scope_position_z')]
            quat = [g(pre + c) for c in ('orientation_w', 'orientation_x',
                                         'orientation_y', 'orientation_z')]
            inst = g(pre + 'instrument_type')
            entry = {
                'position_mm': pos,
                'scope_position_mm': scope,
                'orientation_wxyz': quat,
                'gripper_angle': g(pre + 'gripper_angle'),
                'instrument_type': inst,
                'instrument': instrument_label(inst) if inst is not None else None,
                'energy_instrument_status': g(pre + 'energy_instrument_status'),
            }
            entry['dpos_mm'] = None
            if prev is not None and all(v is not None for v in scope):
                dv: list[float] = []
                ok = True
                for k, c in enumerate(('scope_position_x', 'scope_position_y',
                                       'scope_position_z')):
                    pv = prev.get(pre + c)
                    if pv is None:
                        ok = False
                        break
                    try:
                        pf = float(pv)
                    except (TypeError, ValueError):
                        ok = False
                        break
                    if pf != pf:  # NaN
                        ok = False
                        break
                    dv.append(scope[k] - pf)
                if ok:
                    entry['dpos_mm'] = round(
                        float(np.sqrt(sum(x * x for x in dv))), 4)
            arms[f'arm{a}'] = entry
        return {'row': int(row), 'arms': arms}

    # -------------------------------------------------------------- motion
    @staticmethod
    def _joint_values(values: np.ndarray, rows: np.ndarray) -> list:
        """JSON-safe joint samples: missing/invalid values stay gaps, not zero."""
        return [round(float(value), 4) if np.isfinite(value) else None
                for value in values[rows]]

    @staticmethod
    def _raw_joint_series(session: Path, df: pd.DataFrame,
                          arms: list[int]) -> dict:
        """Interpolate raw TwinCAT joints for alignments created without them.

        Early alignment revisions omitted joint columns. Reading the original
        robot tracks here keeps those sessions reviewable without rewriting or
        rebuilding any user data. PLC Joint_Angles values are already expressed
        in degrees; no radian conversion is applied.
        """
        time_col = next((c for c in ('timeline_timestamp_ns', 'anchor_timestamp_ns_plc')
                         if c in df.columns), None)
        if time_col is None or not arms:
            return {}
        from infrastructure.persistence.session_reader import (
            SessionReadError,
            build_session_manifest,
        )
        from infrastructure.persistence.alignment_inputs import AlignmentError, load_arm_tracks

        try:
            manifest = build_session_manifest(session)
            tracks = load_arm_tracks(manifest, session)
            metadata = load_session_json(session)
            max_gap_ms = (metadata.get('capture_processing') or {}).get(
                'max_match_gap_ms', 18)
            max_gap_ns = int(float(max_gap_ms) * 1e6)
            times = df[time_col].to_numpy(dtype=np.int64)
        except (OSError, ValueError, KeyError, TypeError,
                SessionReadError, AlignmentError):
            return {}

        out: dict = {}
        for arm in arms:
            track = tracks.get(arm)
            if track is None or not track.joints or track.timestamps_ns.size < 2:
                continue
            ts = track.timestamps_ns
            right = np.searchsorted(ts, times, side='left')
            left = right - 1
            valid = (left >= 0) & (right < ts.size)
            safe_right = np.clip(right, 0, ts.size - 1)
            safe_left = np.clip(left, 0, ts.size - 1)
            valid &= (ts[safe_right] - ts[safe_left]) <= max_gap_ns
            series = {}
            for joint, values in sorted(track.joints.items()):
                interpolated = np.full(times.size, np.nan, dtype=float)
                if np.any(valid):
                    interpolated[valid] = np.interp(
                        times[valid].astype(float), ts.astype(float),
                        np.asarray(values, dtype=float))
                series[joint] = interpolated
            out[f'arm{arm}'] = series
        return out

    def motion(self, name: str, stride: int | None = None,
               points: int = 2000) -> dict:
        """Compact per-arm joint-angle curves on the alignment time grid.

        ``dpos`` and ``gripper`` remain in the payload for API compatibility,
        but the current frontend renders only ``joints`` in source degrees.
        Missing values are null so the plot leaves gaps instead of inventing
        zero-angle motion. Downsampling keeps every series within ``points``.
        """
        grid = self.frame_grid(name)
        df = grid.rows
        n = len(df)
        if stride is None:
            stride = max(1, int(np.ceil(n / max(1, int(points)))))
        else:
            stride = max(1, int(stride))
        rows = np.arange(0, n, stride)
        payload: dict = {
            'n_rows': n,
            'stride': stride,
            'rows': rows.tolist(),
            'dpos': {},
            'gripper': {},
            'joints': {},
            'joint_units': 'deg',
        }
        missing_joint_arms = []
        for a in ARMS:
            arm = f'arm{a}'
            col = f'{arm}_scope_position_x'
            if col in df.columns:
                dx = df[f'{arm}_scope_position_x'].to_numpy(dtype=float)
                dy = df[f'{arm}_scope_position_y'].to_numpy(dtype=float)
                dz = df[f'{arm}_scope_position_z'].to_numpy(dtype=float)
                d = np.zeros(n)
                d[1:] = np.sqrt((dx[1:] - dx[:-1]) ** 2
                                + (dy[1:] - dy[:-1]) ** 2
                                + (dz[1:] - dz[:-1]) ** 2)
                d = np.nan_to_num(d, nan=0.0, posinf=0.0, neginf=0.0)
                payload['dpos'][arm] = np.round(d[rows], 4).tolist()

            prefix = f'{arm}_joint_'
            columns = [c for c in df.columns if c.startswith(prefix)
                       and c[len(prefix):].isdigit()]
            columns.sort(key=lambda c: int(c[len(prefix):]))
            if columns:
                payload['joints'][arm] = {
                    c[len(f'{arm}_'):]: self._joint_values(
                        df[c].to_numpy(dtype=float), rows)
                    for c in columns
                }
            else:
                missing_joint_arms.append(a)

        raw_joints = self._raw_joint_series(
            grid.session_dir, df, missing_joint_arms)
        for arm, series in raw_joints.items():
            payload['joints'][arm] = {
                joint: self._joint_values(values, rows)
                for joint, values in series.items()
            }

        col = 'arm1_gripper_angle'
        if col in df.columns:
            g = np.nan_to_num(df[col].to_numpy(dtype=float),
                              nan=0.0, posinf=0.0, neginf=0.0)
            payload['gripper']['arm1'] = np.round(g[rows], 3).tolist()
        return payload

    # --------------------------------------------------------- annotations
    def read_annotations(self, name: str) -> dict:
        p = sl.annotations_path(self.session_dir(name))
        return _read_json_object(p, dict(DEFAULT_ANNOTATIONS))

    def write_annotations(self, name: str, ann: dict) -> None:
        d = self.session_dir(name)
        atomic_write_json(sl.annotations_path(d), ann)

    # ------------------------------------------------- review manifest
    def manifest_path(self) -> Path:
        """sessions/review_manifest.json — batch queue (PyQt5 parity)."""
        return self.root / 'review_manifest.json'

    def read_manifest(self) -> dict:
        p = self.manifest_path()
        manifest = _read_json_object(p, {})
        if any(not isinstance(entry, dict) for entry in manifest.values()):
            raise SessionDataError(f'Expected review entries to be objects in {p}')
        return manifest

    def update_manifest(self, name: str, status: str, reviewed_at: str) -> None:
        """Mirror the PyQt5 review tool's _update_manifest (same key order)."""
        manifest = self.read_manifest()
        manifest[name] = {'status': status, 'reviewed_at': reviewed_at,
                          'has_annotations': True}
        atomic_write_json(self.manifest_path(), manifest)

    def review_queue(self) -> dict:
        """Pending sessions (manifest status not approved/rejected), PyQt5 parity.

        PyQt5's batch mode (collect_sessions) only queues sessions WITH an
        alignment CSV — sessions without one cannot be reviewed and are
        excluded from the queue.
        """
        manifest = self.read_manifest()
        sessions = [s for s in self.list_sessions() if s.get('has_alignment')]
        pending = [s['name'] for s in sessions
                   if manifest.get(s['name'], {}).get('status')
                   not in ('approved', 'rejected')]
        return {'pending': pending, 'n_pending': len(pending),
                'n_total': len(sessions)}
