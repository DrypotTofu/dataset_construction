"""Enumerate actual HWS input formats without starting either device."""
from pathlib import Path
import json
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from infrastructure.acquisition.hws.hws_capture import HwsCapture

capture = HwsCapture()
try:
    report = {'version': capture.version(), 'devices': []}
    for device in capture.devices():
        report['devices'].append({**device, 'formats': capture.formats(device['index'])})
    print(json.dumps(report, ensure_ascii=False, indent=2))
finally:
    capture.close()
