"""Serialize annotation documents for clients with limited integer precision."""
from copy import deepcopy

from domain.annotations import AnnotationDocument


def document_payload(doc: AnnotationDocument, precision_strings: bool) -> dict:
    data = doc.to_dict()
    if precision_strings:
        intervals = (data['segments'] + data['kept_ranges'] + data['excluded_ranges']
                     + ([data['trim']] if data['trim'] else []))
        for interval in intervals:
            for key in ('start_ns', 'end_ns'):
                interval[key] = str(interval[key])
        for event in data.get('events', ()):
            event['timestamp_ns'] = str(event['timestamp_ns'])
        for segment in data['segments']:
            if 'recovery_start_ns' in segment:
                segment['recovery_start_ns'] = str(segment['recovery_start_ns'])
        if data.get('migrated_from'):
            migration = deepcopy(data['migrated_from'])
            trim = migration.get('trim')
            if isinstance(trim, dict):
                for key in ('start_ns', 'end_ns'):
                    if key in trim and trim[key] is not None:
                        trim[key] = str(trim[key])
            data['migrated_from'] = migration
    return data
