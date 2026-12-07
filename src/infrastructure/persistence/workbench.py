"""Compose the dataset workbench with local files and exporter adapters."""
from __future__ import annotations

from pathlib import Path

from PIL import Image

from application.episode.builder import load_grid_rows
from application.export.workbench import DatasetWorkbench
from domain.vocabulary import Vocabulary
from infrastructure.config.vocabulary import load_formal_vocabulary
from infrastructure.config.vocabulary_catalog import VocabularyCatalog
from infrastructure.exporters import create_exporter
from infrastructure.persistence.alignment_workspace import create_alignment_adjuster
from infrastructure.persistence.annotations import AnnotationRepository, V2_REL
from infrastructure.persistence.alignment_meta import metadata_files, read_meta, matches_file, reviewed_alignment_key
from infrastructure.persistence.atomic_io import file_lock, read_json, file_fingerprint
from infrastructure.persistence.workbench_state import WorkbenchState
from infrastructure.persistence.input_snapshot import input_snapshot
from infrastructure.video.quality import inspect_frame


class LocalWorkbenchFiles:
    def __init__(self, session: Path):
        self.session = session
        self.state = WorkbenchState(session)

    def create_adjuster(self, profile):
        return create_alignment_adjuster(self.session, profile=profile)

    def annotation(self, *, timeline=None, vocabulary=None):
        return AnnotationRepository(self.session, timeline=timeline, vocabulary=vocabulary)

    def alignment_key(self, directory, inputs):
        review = {} if 'meta.json' in inputs['derived'] else self.state.read('alignment_review') or {}
        return reviewed_alignment_key(self.session, directory, inputs, review)

    def input_snapshot(self):
        return input_snapshot(self.session)

    def stored_annotation(self):
        return read_json(self.session / V2_REL)

    @staticmethod
    def resolve_vocabulary(lock: dict):
        return VocabularyCatalog().resolve_lock(lock)

    @staticmethod
    def image_size(path: Path) -> tuple[int, int]:
        with Image.open(path) as image:
            return image.height, image.width

    load_vocabulary = staticmethod(load_formal_vocabulary)
    create_exporter = staticmethod(create_exporter)
    read_json = staticmethod(read_json)
    read_meta = staticmethod(read_meta)
    metadata_files = staticmethod(metadata_files)
    matches_file = staticmethod(matches_file)
    lock = staticmethod(file_lock)
    fingerprint = staticmethod(file_fingerprint)
    inspect_frame = staticmethod(inspect_frame)
    read_grid = staticmethod(load_grid_rows)


def create_dataset_workbench(session: Path, profile=None,
                             vocabulary: Vocabulary | None = None) -> DatasetWorkbench:
    adjuster = create_alignment_adjuster(session, profile=profile)
    return DatasetWorkbench(adjuster, LocalWorkbenchFiles(adjuster.session_dir), vocabulary)
