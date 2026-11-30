"""Serialize annotation documents for clients with limited integer precision."""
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
    return data
