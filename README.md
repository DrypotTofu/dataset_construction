# datacollection

手术机器人多模态数据采集、时间对齐、标注与训练数据集生成平台。平台记录 HWS 内窥镜、MVS 腕部相机和 TwinCAT ADS 四臂运动学数据，支持清洗、质量验收以及 LeRobot 和 Open-H 导出。

## 安装

```bash
conda env create -f environment.yml
conda activate SurgDataColl
python -m pip install -e . --no-deps
```

也可在现有 Python 环境中先执行 `python -m pip install -r requirements.txt`。采集机需要 HWS Capture SDK、海康机器人 MVS SDK、Beckhoff ADS 运行库和 `pyads`。发行包名称为 `datacollection`，Python 入口与模块路径见 [迁移映射](docs/architecture/migration-map.md)。

## 录制和处理

Windows 上双击 [start_web_platform.bat](start_web_platform.bat)。启动器优先使用 `SurgDataColl`，在 Web 服务就绪后打开浏览器。默认端口为 8765，发生冲突时会显示实际端口。可通过 `DATACOLLECTION_PYTHON` 指定解释器。更新或退出前，在 Web 面板停止正在进行的录制，再按 Ctrl+C 结束服务。

```bash
python -m interfaces.web.app --host 127.0.0.1 --port 8765
python -m interfaces.cli.preview_connected_cameras
python -m interfaces.cli.preview_single_camera --stream endoscope.right
python run_acquisition.py --config config/acquisition/default.yaml --duration 300
```

[默认采集配置](config/acquisition/default.yaml) 使用 HWS HDPro1/HDPro2 的输入帧时间和两台腕部 MVS 相机的 `ExposureEnd` 时间。录制前可在 Web「采集」面板检查相机、ADS、磁盘和会话名称。四路视频首帧成功落盘后，平台会显示正在录制。使用「停止并保存」结束会话。

在数据集工作台完成时间对齐，在「视频清洗」确定统一保留区间，然后进行任务标注、Episode 验收及导出。Web「数据目录」可切换会话根目录及采集输出目录。初始浏览目录为 `data/sessions/`，已有 Web 设置和采集配置中的显式输出路径继续生效。历史 `sessions/` 可从数据目录面板打开。

```bash
python -m infrastructure.persistence.legacy_alignment --session data/sessions/<session_name>
python -m interfaces.cli.verify_alignment --session data/sessions/<session_name>
datacollection episode build --session data/sessions/<session_name>
datacollection export run --format lerobot --session data/sessions/<session_name>
python -m infrastructure.video.images_to_video --session data/sessions/<session_name> --timestamp-overlay
python -m interfaces.cli.collect_calibration --session data/sessions/<calibration_session> --board 9x6 --square-mm 22.5
```

`python -m interfaces.cli` 也可运行统一 CLI。采集硬件绑定、曝光时间语义及实机检查见 [采集指南](docs/guides/acquisition.md)。

## 目录导航

| 路径 | 内容 |
| --- | --- |
| `src/domain/` | 领域模型、对齐、运动学及纯规则 |
| `src/application/` | 采集、对齐、标注、Episode、导出及任务用例 |
| `src/infrastructure/` | SDK、配置、持久化、视频、导出及子进程实现 |
| `src/interfaces/` | FastAPI、前端静态文件及 CLI |
| `src/resources/` | wheel 构建时暂存配置的包，快照来自 `config/` |
| [config/](config/README.md) | 可编辑的采集、处理、导出与词表配置 |
| [docs/](docs/README.md) | 架构、指南、参考和历史文档 |
| [tests/](tests/README.md) | 自动化测试与硬件验收约定 |
| [tools/](tools/README.md) | 人工运行的探针、诊断、验证及维护工具 |
| `data/` | 会话、标定结果与数据集 |
| `var/` | 本地日志、状态、缓存及临时目录 |

开发约定见 [AGENTS.md](AGENTS.md)。
