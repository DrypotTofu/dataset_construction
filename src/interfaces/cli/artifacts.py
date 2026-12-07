"""Atomic publication for local command outputs."""
from __future__ import annotations

import tempfile
from contextlib import contextmanager
from pathlib import Path
from infrastructure.persistence.alignment_revisions import RevisionConflict
from infrastructure.persistence.annotations import AnnotationRepository
from domain.fingerprints import sha256_json
from infrastructure.persistence.atomic_io import file_lock
from application.jobs.execution import current_job_id, publish_job_output
from infrastructure.persistence.input_snapshot import input_snapshot
from infrastructure.persistence.lineage import ArtifactRecord, read_lineage, write_lineage, write_lineage_index
from interfaces.cli.session import _job_params


def _artifact_index_needs_repair(index_path: Path, lineage_path: Path) -> bool:
    current = read_lineage(index_path)
    if current is None:
        return True
    current_path = Path(current.artifact.path) / 'lineage.json'
    try:
        current_mtime = current_path.stat().st_mtime_ns
    except FileNotFoundError:
        return True
    return lineage_path.stat().st_mtime_ns > current_mtime


@contextmanager
def _artifact_output(args, adjuster, doc, snapshot, kind, *, check_publication=None,
                     parameters=None):
    session = adjuster.session_dir
    key = sha256_json({'inputs': snapshot, 'parameters': {**_job_params(args), **(parameters or {})},
                       'profile': adjuster.config_hash, 'code': adjuster.code_version})
    group = session / kind
    target = (Path(args.out) if args.out else group / key[:16]).resolve()
    index_path = group / 'lineage.json'
    annotation = AnnotationRepository(session)
    target.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(target, timeout_s=60, stale_after_s=3600):
        if target.exists():
            lineage_path = target / 'lineage.json'
            previous = read_lineage(lineage_path)
            if previous is not None and previous.artifact.extra.get('key') == key:
                if check_publication or args.out is None:
                    with adjuster._revision_lock(), file_lock(annotation.path):
                        if check_publication:
                            check_publication()
                        if args.out is None and _artifact_index_needs_repair(index_path, lineage_path):
                            if input_snapshot(session) != snapshot:
                                raise RevisionConflict('alignment or annotation changed before publication')
                            with publish_job_output():
                                write_lineage_index(index_path, target)
                yield target, None
                return
            raise FileExistsError(f'{target} exists with different inputs')
        with tempfile.TemporaryDirectory(prefix='.stage-', dir=target.parent) as tmp:
            stage = Path(tmp) / 'artifact'
            yield target, stage
            common = {'session_id': adjuster.manifest.session_id,
                      'alignment_revision': snapshot['alignment_revision'],
                      'annotation_revision': doc.revision}
            parents = [
                ArtifactRecord(kind='alignment', path=str(
                    adjuster.store.revision_dir(snapshot['alignment_revision'])
                    if snapshot['alignment_revision'] else session / 'alignment' / 'auto'),
                    **common),
                ArtifactRecord(kind='annotation', path=str(annotation.path), **common),
            ]
            extra = {'key': key, 'inputs': snapshot}
            if parameters and 'frame_digests' in parameters:
                extra['frame_digests'] = parameters['frame_digests']
            record = ArtifactRecord(path=str(target), kind=kind, **common,
                                    config_hash=adjuster.config_hash,
                                    code_version=adjuster.code_version,
                                    job_id=current_job_id(), extra=extra)
            with adjuster._revision_lock(), file_lock(annotation.path):
                if input_snapshot(session) != snapshot:
                    raise RevisionConflict('alignment or annotation changed before publication')
                if check_publication:
                    check_publication()
                with publish_job_output():
                    # Stamp the immutable lineage in publication order, under the revision lock.
                    write_lineage(stage / 'lineage.json', record, parents)
                    stage.rename(target)
                    if args.out is None:
                        write_lineage_index(index_path, target)
