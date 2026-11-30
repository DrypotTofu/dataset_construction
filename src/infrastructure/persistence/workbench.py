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
from infrastructure.persistence.atomic_io import atomic_write_json, file_lock, read_json, sha256_file
from infrastructure.persistence.input_snapshot import input_snapshot
from infrastructure.video.quality import inspect_frame


class LocalWorkbenchFiles:
    def __init__(self, session: Path):
        self.session = session

    def create_adjuster(self, profile):
        return create_alignment_adjuster(self.session, profile=profile)

    def annotation(self, *, timeline=None, vocabulary=None):
        return AnnotationRepository(self.session, timeline=timeline, vocabulary=vocabulary)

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
    write_json = staticmethod(atomic_write_json)
    lock = staticmethod(file_lock)
    sha256_file = staticmethod(sha256_file)
    inspect_frame = staticmethod(inspect_frame)
    read_grid = staticmethod(load_grid_rows)


def create_dataset_workbench(session: Path, profile=None,
                             vocabulary: Vocabulary | None = None) -> DatasetWorkbench:
    adjuster = create_alignment_adjuster(session, profile=profile)
    return DatasetWorkbench(adjuster, LocalWorkbenchFiles(adjuster.session_dir), vocabulary)
