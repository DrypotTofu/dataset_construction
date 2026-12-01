"""Validate a saved workbench annotation document."""
from __future__ import annotations

import argparse
import json

from domain.vocabulary import VocabularyError
from infrastructure.persistence.annotations import AnnotationRepository
from infrastructure.persistence.workbench import create_dataset_workbench
from interfaces.cli.session import _add_profile, _profile, _session


def cmd_annotate(args) -> int:
    session = _session(args)
    doc = AnnotationRepository(session).read()
    if doc is None:
        print('no workbench annotations found')
        return 1
    if not doc.vocabulary_lock:
        raise VocabularyError('save the annotation with a locked vocabulary in the workbench')
    workbench = create_dataset_workbench(session, _profile(args))
    timeline = workbench.adjuster.timeline_for_revision(args.annotation_alignment_revision)
    repo = AnnotationRepository(session, timeline=timeline, vocabulary=workbench.vocabulary)
    result = repo.validate(doc, require_task=True)
    print(json.dumps({'validation': result.to_dict(), 'revision': doc.revision,
                      'segments': len(doc.segments)}, ensure_ascii=False, indent=2))
    return 0 if result.ok else 2


def _add_annotate_args(parser: argparse.ArgumentParser) -> None:
    _add_profile(parser)
    parser.add_argument('--annotation-alignment-revision', type=int, default=None)
