"""Convert a saved image sequence back to a video file.

The script reads `metadata.csv` in the input directory to get the correct frame
order and timestamps. It can either use a user-supplied FPS or compute the
average FPS from the metadata.

Usage:
    python -m infrastructure.video.images_to_video --dir sessions/<session>/camera_arm_1 \
        --output out.mp4 --fps 30

    # Burn Beijing timestamps into each frame
    python -m infrastructure.video.images_to_video --dir sessions/<session>/camera_arm_1 \
        --output out.mp4 --timestamp-overlay

Codec notes:
    - mp4v / avc1 : MP4 container (widely compatible)
    - MJPG         : AVI container, lossless-ish per frame, large files
    - XVID         : AVI container
"""
from __future__ import annotations

import argparse
import csv
import logging
import math
import shutil
import tempfile
from pathlib import Path
from uuid import uuid4

import cv2
import numpy as np


from domain.acquisition_time import ns_to_beijing_iso8601
from domain.alignment.columns import stream_column_key
from domain.paths import path_component

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s'
)
logger = logging.getLogger(__name__)


def compute_average_fps(rows: list[dict]) -> float:
    if len(rows) < 2:
        return 30.0
    timestamps = [int(r['timestamp_ns']) for r in rows]
    duration_s = (timestamps[-1] - timestamps[0]) / 1e9
    return (len(timestamps) - 1) / duration_s if duration_s > 0 else 30.0


def draw_timestamp(frame: np.ndarray, ts_ns: int) -> np.ndarray:
    """Overlay Beijing timestamp in the top-left corner."""
    beijing = ns_to_beijing_iso8601(ts_ns) or str(ts_ns)
    cv2.putText(
        frame,
        beijing,
        (10, 30),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.7,
        (0, 255, 0),
        2,
        lineType=cv2.LINE_AA,
    )
    return frame


def images_to_video(
    input_dir: Path,
    output_path: Path,
    fps: float | None,
    codec: str,
    timestamp_overlay: bool,
    start_sec: float | None = None,
    end_sec: float | None = None,
) -> None:
    metadata_path = input_dir / 'metadata.csv'
    if not metadata_path.exists():
        raise FileNotFoundError(f'No metadata.csv found in {input_dir}')

    with open(metadata_path, 'r', encoding='utf-8-sig', newline='') as f:
        rows = list(csv.DictReader(f))

    if not rows:
        raise ValueError(f'No frames listed in {metadata_path}')

    # Sort by index to ensure correct frame order.
    rows.sort(key=lambda r: int(r['index']))

    # Optional segment selection: seconds relative to the first frame.
    if start_sec is not None or end_sec is not None:
        t0 = int(rows[0]['timestamp_ns'])
        lo = t0 + int(start_sec * 1e9) if start_sec is not None else None
        hi = t0 + int(end_sec * 1e9) if end_sec is not None else None
        rows = [r for r in rows
                if (lo is None or int(r['timestamp_ns']) >= lo)
                and (hi is None or int(r['timestamp_ns']) <= hi)]
        if not rows:
            raise ValueError(
                f'Segment [{start_sec}, {end_sec}] s selects no frames in {input_dir}')
        logger.info('Segment [%s, %s] s -> %d frames (idx %s..%s)',
                    start_sec, end_sec, len(rows), rows[0]['index'], rows[-1]['index'])

    write_video_rows(input_dir, output_path, rows, fps, codec, timestamp_overlay)


def write_video_rows(input_dir: Path, output_path: Path, rows: list[dict],
                     fps: float | None, codec: str, timestamp_overlay: bool,
                     *, strict: bool = False) -> None:
    if not rows:
        raise ValueError(f'No frames selected for {output_path}')
    if fps is None:
        fps = compute_average_fps(rows)
        logger.info('Using computed average FPS: %.2f', fps)
    else:
        logger.info('Using requested FPS: %.2f', fps)

    if not math.isfinite(fps) or fps <= 0:
        raise ValueError(f'FPS must be positive and finite, got {fps}')
    if len(codec) != 4 or not codec.isascii():
        raise ValueError(f'Codec must be a four-character ASCII FourCC, got {codec!r}')

    root = input_dir.resolve()
    paths = []
    for row in rows:
        path = (root / row['filename']).resolve()
        if path == root or not path.is_relative_to(root):
            raise ValueError(f'Frame reference outside the input directory: {row["filename"]!r}')
        paths.append(path)
    first_image_path = paths[0]
    first_frame = cv2.imread(str(first_image_path))
    if first_frame is None:
        raise RuntimeError(f'Cannot read first frame: {first_image_path}')
    h, w = first_frame.shape[:2]

    fourcc = cv2.VideoWriter_fourcc(*codec)
    written = 0
    with tempfile.TemporaryDirectory(prefix='.video-', dir=output_path.parent) as stage:
        staged = Path(stage) / output_path.name
        writer = cv2.VideoWriter(str(staged), fourcc, fps, (w, h))
        try:
            if not writer.isOpened():
                raise RuntimeError(f'Cannot open VideoWriter with codec {codec} for {output_path}')
            for index, (row, img_path) in enumerate(zip(rows, paths)):
                frame = first_frame if index == 0 else cv2.imread(str(img_path))
                if frame is None or frame.shape[:2] != (h, w):
                    if strict:
                        raise RuntimeError(f'Unreadable or inconsistent frame: {img_path}')
                    logger.warning('Skipping unreadable or inconsistent frame: %s', img_path)
                    continue
                if timestamp_overlay:
                    frame = draw_timestamp(frame, int(row['timestamp_ns']))
                writer.write(frame)
                written += 1
        finally:
            writer.release()
        if not written or not staged.is_file() or not staged.stat().st_size:
            raise RuntimeError(f'No frames were written to {output_path}')
        staged.replace(output_path)
    logger.info('Wrote %d frames to %s at %.2f fps', written, output_path, fps)


def main() -> int:
    parser = argparse.ArgumentParser(description='Convert saved image sequence to video')
    parser.add_argument('--dir', type=str,
                        help='Directory containing metadata.csv and images')
    parser.add_argument('--output', type=str,
                        help='Output video file path')
    parser.add_argument('--session', type=Path, help='SDK capture session with an active alignment')
    parser.add_argument('--fps', type=float, default=None,
                        help='Output FPS (default: compute from metadata)')
    parser.add_argument('--codec', type=str, default='mp4v',
                        help='FourCC codec (default: mp4v; try MJPG for AVI)')
    parser.add_argument('--timestamp-overlay', action='store_true',
                        help='Burn Beijing timestamps into each frame')
    parser.add_argument('--start-sec', type=float, default=None,
                        help='Segment start in seconds relative to first frame')
    parser.add_argument('--end-sec', type=float, default=None,
                        help='Segment end in seconds relative to first frame')
    args = parser.parse_args()
    if args.session:
        from infrastructure.version import detect_code_version
        from infrastructure.process.job_execution import run_operation

        def export() -> int:
            aligned_session_videos(args.session, args.codec, args.timestamp_overlay)
            return 0

        return run_operation(args.session, 'video',
                             {'codec': args.codec, 'timestamp_overlay': args.timestamp_overlay},
                             key=None, config_hash='', code_version=detect_code_version(),
                             operation=export)
    if not (args.dir and args.output):
        parser.error('--dir and --output are required for single-stream conversion')

    images_to_video(
        input_dir=Path(args.dir),
        output_path=Path(args.output),
        fps=args.fps,
        codec=args.codec,
        timestamp_overlay=args.timestamp_overlay,
        start_sec=args.start_sec,
        end_sec=args.end_sec,
    )
    return 0


def aligned_session_videos(session: Path, codec: str, timestamp_overlay: bool) -> None:
    from infrastructure.persistence.session_reader import build_session_manifest
    from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
    from infrastructure.persistence.alignment_revisions import RevisionConflict
    from infrastructure.persistence.annotations import AnnotationRepository
    from domain.timeline import TimeRange
    from application.episode.builder import EpisodeBuilder, _median_step, load_grid_rows
    from infrastructure.persistence.atomic_io import file_lock
    from application.jobs.execution import current_job_id, publish_job_output
    from infrastructure.persistence.input_snapshot import input_snapshot
    from infrastructure.persistence.lineage import ArtifactRecord, write_lineage
    from infrastructure.persistence.workbench import create_dataset_workbench

    snapshot = input_snapshot(session)
    manifest = build_session_manifest(session)
    adjuster = create_alignment_adjuster(session, manifest=manifest)
    store = adjuster.store
    revision = snapshot['alignment_revision']
    folder = store.revision_dir(revision) if revision else session / 'alignment' / 'auto'
    grid_file = folder / 'grid.csv'
    if revision == 0 and not grid_file.is_file():
        grid_file = adjuster.materialize_auto() / 'grid.csv'
    grid = load_grid_rows(grid_file)
    if not grid:
        raise ValueError('The active alignment has no rows')
    step = _median_step(grid)
    annotations = AnnotationRepository(session)
    document = None
    if 'cleaning_sha256' in snapshot:
        workbench = create_dataset_workbench(session)
        if not workbench.cleaning_status()['ready']:
            raise RevisionConflict('review the cleaning range against the active alignment')
        document = workbench.with_cleaning(annotations.read())
    timestamps = [int(row['timeline_timestamp_ns']) for row in grid]
    bounds = TimeRange(timestamps[0], timestamps[-1] + step)
    ranges = EpisodeBuilder.retained_ranges(bounds, document) if document else [bounds]
    out = session / 'previews'
    stage = Path(tempfile.mkdtemp(prefix='.previews-', dir=session))
    try:
        for number, interval in enumerate(ranges, start=1):
            selected = [row for t, row in zip(timestamps, grid)
                        if interval.start_ns <= t < interval.end_ns]
            if not selected:
                continue
            for stream in manifest.image_streams:
                stream_id = path_component(stream.stream_id)
                key = stream_column_key(stream_id)
                frame_root = (session / stream.path).resolve()
                if not frame_root.is_relative_to(session.resolve()):
                    raise ValueError(f'frame root escapes the session: {stream_id}')
                try:
                    rows = [{'filename': path_component(row[f'{key}.filename']),
                             'timestamp_ns': int(row[f'{key}.aligned_timestamp_ns'])} for row in selected]
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError(f'{stream_id}: invalid preview alignment row: {exc}') from exc
                for row in rows:
                    if not (frame_root / row['filename']).resolve().is_relative_to(frame_root):
                        raise ValueError(f'{stream_id}: frame escapes its root')
                target = stage / f'{stream_id}.v{revision:04d}.part{number:02d}.mp4'
                write_video_rows(frame_root, target, rows, round(1e9 / step, 6),
                                 codec, timestamp_overlay, strict=True)
        files = sorted(stage.iterdir())
        if not files:
            raise ValueError('No preview frames in the retained ranges')
        with adjuster._revision_lock(), file_lock(annotations.path):
            if input_snapshot(session) != snapshot:
                raise RevisionConflict('capture, annotation or alignment changed during preview export')
            with publish_job_output():
                generation = out / 'generations' / uuid4().hex
                if not generation.resolve().is_relative_to(session.resolve()):
                    raise ValueError('preview generation escapes the session')
                generation.parent.mkdir(parents=True, exist_ok=True)
                record = ArtifactRecord(
                    path=str(out), kind='video', session_id=manifest.session_id,
                    alignment_revision=revision, annotation_revision=document.revision if document else 0,
                    config_hash=adjuster.config_hash, code_version=adjuster.code_version,
                    job_id=current_job_id(), extra={
                        'inputs': snapshot,
                        'files': [(generation / file.name).relative_to(out).as_posix()
                                  for file in files],
                    })
                stage.rename(generation)
                try:
                    # Readers keep the previous complete set until this atomic
                    # manifest update publishes the new generation.
                    write_lineage(out / 'lineage.json', record)
                except Exception:
                    try:
                        generation.rename(stage)
                    except OSError:
                        logger.warning('Could not return unpublished previews to staging: %s',
                                       generation, exc_info=True)
                    raise
                logger.info('Published %d previews in %s', len(files), generation)
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)


if __name__ == '__main__':
    raise SystemExit(main())
