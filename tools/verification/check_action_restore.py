"""Read-only verification that Action capture restored both cameras to free mode."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))
from infrastructure.acquisition.mvs.mvs_capture import MVSCapture, sdk_context

with sdk_context() as sdk:
    values = {}
    for ip in ('169.254.94.1', '169.254.25.1'):
        with MVSCapture(sdk, ip) as capture:
            value = sdk.MVCC_ENUMVALUE()
            code = capture.cam.MV_CC_GetEnumValue('TriggerMode', value)
            if code != 0:
                raise RuntimeError(f'{ip}: GetEnumValue failed 0x{code & 0xffffffff:08x}')
            values[ip] = int(value.nCurValue)
print(values)
assert all(value == sdk.MV_TRIGGER_MODE_OFF for value in values.values()), values
