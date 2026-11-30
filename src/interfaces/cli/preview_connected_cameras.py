"""List available HWS and MVS devices."""

from infrastructure.acquisition.camera_sdk import scan_cameras


def main() -> int:
    report = scan_cameras()
    for device in report['entries']:
        print(device['backend'], device['selector'], device.get('model', ''))
    for sdk, error in report['errors'].items():
        print(sdk, error)
    return 0 if report['entries'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
