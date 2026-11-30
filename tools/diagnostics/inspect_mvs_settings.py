"""Read Hikrobot MVS camera parameters without starting acquisition or writing nodes."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'src'))

from infrastructure.acquisition.mvs.mvs_capture import MVSCapture, _devices, sdk_context


def text(raw: bytes) -> str:
    return bytes(raw).split(b'\0', 1)[0].decode(errors='replace')


def main() -> None:
    config = yaml.safe_load((ROOT / 'config' / 'acquisition/default.yaml').read_text(encoding='utf-8'))
    streams = [s for s in config['sources'] if s.get('type') == 'mvs_camera_process']
    report = []
    with sdk_context() as sdk:
        devices = {ip: gige for ip, _, gige in _devices(sdk)}
        for stream in streams:
            ip = stream['ip_address']
            item = {'stream_id': stream['stream_id'], 'ip_address': ip, 'online': ip in devices}
            if ip not in devices:
                report.append(item)
                continue
            gige = devices[ip]
            item.update(model=text(gige.chModelName), serial=text(gige.chSerialNumber),
                        device_user_id=text(gige.chUserDefinedName))
            values = {}
            with MVSCapture(sdk, ip) as capture:
                for node in ('Width', 'Height', 'OffsetX', 'OffsetY',
                             'BalanceRatioR', 'BalanceRatioG', 'BalanceRatioB'):
                    value = sdk.MVCC_INTVALUE_EX()
                    code = capture.cam.MV_CC_GetIntValueEx(node, value)
                    values[node] = int(value.nCurValue) if code == 0 else f'error_0x{code & 0xffffffff:08x}'
                for node in ('AcquisitionFrameRate', 'ResultingFrameRate',
                             'ExposureTime', 'Gain', 'Gamma'):
                    value = sdk.MVCC_FLOATVALUE()
                    code = capture.cam.MV_CC_GetFloatValue(node, value)
                    values[node] = float(value.fCurValue) if code == 0 else f'error_0x{code & 0xffffffff:08x}'
                for node in ('PixelFormat', 'ExposureAuto', 'GainAuto', 'BalanceWhiteAuto'):
                    value = sdk.MVCC_ENUMVALUE()
                    code = capture.cam.MV_CC_GetEnumValue(node, value)
                    values[node] = int(value.nCurValue) if code == 0 else f'error_0x{code & 0xffffffff:08x}'
                    if code == 0:
                        entry = sdk.MVCC_ENUMENTRY()
                        entry.nValue = values[node]
                        symbolic = capture.cam.MV_CC_GetEnumEntrySymbolic(node, entry)
                        values[node + 'Name'] = (text(entry.chSymbolic) if symbolic == 0
                                                 else f'error_0x{symbolic & 0xffffffff:08x}')
                pixel = values['PixelFormat']
                if isinstance(pixel, int):
                    names = [name for name in dir(sdk) if name.startswith('PixelType_Gvsp_')
                             and getattr(sdk, name) == pixel]
                    values['PixelFormatName'] = names[0] if names else f'0x{pixel:08x}'
            item['parameters'] = values
            report.append(item)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
