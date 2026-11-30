# 构建与通用诊断

- [build_py.py](build_py.py) 在构建 wheel 时从 `config/` 生成配置快照。
- [network_info.ps1](network_info.ps1) 查看当前启用的网卡及其 IPv4 地址。
- [list_camera_devices.ps1](list_camera_devices.ps1) 查看 Windows 相机设备。

项目维护命令位于 `src/interfaces/cli/`。在 SurgDataColl 环境运行。

```powershell
python -m interfaces.cli.hardware_preflight --full --reserve-minutes 2
python -m interfaces.cli.lerobot_roundtrip --dataset PATH
python -m interfaces.cli.make_video SESSION_PATH OUTPUT_PATH
```
