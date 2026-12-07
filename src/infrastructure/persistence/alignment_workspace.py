"""Wire the alignment workflow to an on-disk session."""
from __future__ import annotations

from pathlib import Path

from application.alignment.adjuster import AlignmentAdjuster
from infrastructure.persistence.input_snapshot import capture_fingerprints
from domain.adjustments import AdjustmentError
from domain.session import SessionManifest
from infrastructure.config.profiles import EffectiveProfile, build_effective_profile, default_processing_profile
from infrastructure.persistence.alignment_inputs import build_alignment, load_camera_track
from infrastructure.persistence.alignment_revisions import RevisionStore, _write_csv_atomic
from infrastructure.persistence.alignment_meta import matches_files, read_meta, save_meta
from infrastructure.persistence.atomic_io import file_lock, file_fingerprint
from infrastructure.persistence.lineage import ArtifactRecord, LineageRecord, read_lineage
from infrastructure.persistence.session_reader import build_session_manifest
from infrastructure.version import detect_code_version


class FileAlignmentWorkspace(RevisionStore):
    def align(self, manifest, **options):
        return build_alignment(self.session_dir, manifest, **options)

    def load_camera(self, stream):
        return load_camera_track(self.session_dir, stream)

    def baseline_manifest(self):
        return read_meta(self.root / 'auto')['manifest']

    def save_baseline(self, rows, quality, manifest):
        out = self.root / 'auto'
        out.mkdir(parents=True, exist_ok=True)
        _write_csv_atomic(out / 'grid.csv', rows)
        record = ArtifactRecord(path=str(out), kind='alignment', session_id=manifest['session_id'],
                                config_hash=manifest['config_hash'], code_version=manifest['code_version'])
        save_meta(out, dict(manifest, grid_size=len(rows)), quality,
                  LineageRecord(record.session_id, record).to_dict())
        # LEGACY-COMPAT(remove-after-v2): remove superseded split files after writing consolidated meta.json
        for name in ('manifest.json', 'quality.json', 'timeline.csv', 'lineage.json'):
            (out / name).unlink(missing_ok=True)
        return out

    def rebuild_lock(self, timeout_s):
        return file_lock(self.root / 'rebuild', timeout_s=timeout_s, stale_after_s=3600.0)

    def capture_hashes(self):
        return capture_fingerprints(self.session_dir)

    def matches_capture(self, manifest, actual):
        return matches_files(self.session_dir, manifest.get('capture_sha256'), actual)

    def input_hashes(self, manifest):
        hashes = {}
        for spec in manifest.streams:
            if spec.modality == 'image':
                path = self.session_dir / spec.path / 'metadata.csv'
                if path.is_file():
                    hashes[f'{spec.path}/metadata.csv'] = file_fingerprint(path)
            elif spec.modality == 'robot_state':
                for path in sorted((self.session_dir / spec.path).glob('robot_pose_arm*/twincat_poses.csv')):
                    hashes[path.relative_to(self.session_dir).as_posix()] = file_fingerprint(path)
        return hashes

    def stale_artifacts(self, revision):
        stale = []
        for name in ('dataset_export', 'episodes', 'previews'):
            artifact = self.session_dir / name
            if not artifact.exists():
                continue
            path = artifact / 'lineage.json' if artifact.is_dir() else artifact.with_suffix(
                artifact.suffix + '.lineage.json')
            record = read_lineage(path)
            if record is None or record.artifact.alignment_revision != revision:
                stale.append(name)
        return stale

    def revision_lineage(self, revision, metadata, previous):
        session_id = metadata['session_id']
        parent = ArtifactRecord(
            path=str(previous.path) if previous else 'alignment/auto',
            kind='alignment', session_id=session_id, alignment_revision=metadata['base_revision'])
        record = ArtifactRecord(
            path=str(self.revision_dir(revision)), kind='alignment', session_id=session_id,
            alignment_revision=revision, config_hash=metadata['config_hash'],
            code_version=metadata['code_version'], job_id=metadata['job_id'])
        return LineageRecord(session_id, record, [parent]).to_dict()


def create_alignment_adjuster(session_dir: str | Path, *, manifest: SessionManifest | None = None,
                              profile: EffectiveProfile | None = None,
                              code_version: str | None = None) -> AlignmentAdjuster:
    session = Path(session_dir)
    if not session.is_dir():
        raise AdjustmentError(f'session directory not found: {session}')
    manifest = manifest or build_session_manifest(session)
    profile = profile or default_processing_profile()
    if processing := manifest.notes.get('capture_processing'):
        alignment = {key: processing[name] for name, key in
                     (('alignment_fps', 'target_fps'), ('max_match_gap_ms', 'max_match_gap_ms'))
                     if name in processing}
        dataset = {'chunk_steps': processing['chunk_steps']} if 'chunk_steps' in processing else {}
        profile = build_effective_profile(profile.data,
                                          overrides={'alignment': alignment, 'dataset': dataset})
    return AlignmentAdjuster(session, manifest=manifest, profile=profile,
                             code_version=code_version or detect_code_version(),
                             workspace=FileAlignmentWorkspace(session))
