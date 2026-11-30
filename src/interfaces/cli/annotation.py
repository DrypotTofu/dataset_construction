"""Command-line annotation migration and validation."""
from __future__ import annotations

import argparse
import json
from application.alignment.adjuster import AlignmentAdjuster
from infrastructure.persistence.annotations import AnnotationRepository
from infrastructure.config.vocabulary import load_vocabulary
from domain.vocabulary import Vocabulary
from interfaces.cli.session import _add_profile, _adjuster


def _repo(args, adjuster: AlignmentAdjuster) -> AnnotationRepository:
    timeline = adjuster.timeline_for_revision(args.annotation_alignment_revision
                                              if hasattr(args,
                                                         'annotation_alignment_revision')
                                              else None)
    vocabulary = load_vocabulary(args.vocabulary)
    return AnnotationRepository(adjuster.session_dir, timeline=timeline,
                                vocabulary=vocabulary)


def cmd_annotate(args) -> int:
    adjuster = _adjuster(args)
    repo = _repo(args, adjuster)
    if args.action == 'migrate':
        doc, report = repo.read_or_migrate(write=args.write)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    doc, report = repo.read_or_migrate(write=False)
    if doc is None:
        print('no annotations found (legacy or v2)')
        return 1
    result = repo.validate(doc, require_task=True)
    print(json.dumps({'report': report, 'validation': result.to_dict(),
                      'revision': doc.revision,
                      'segments': len(doc.segments)},
                     ensure_ascii=False, indent=2))
    return 0 if result.ok else 2


def _add_annotate_args(parser: argparse.ArgumentParser) -> None:
    _add_profile(parser)
    parser.add_argument('--vocabulary', default=None)
    parser.add_argument('--annotation-alignment-revision', type=int, default=None)
