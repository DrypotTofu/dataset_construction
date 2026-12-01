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
python -m interfaces.cli.hardware_preflight --full --reserve-minutes 2
python -m interfaces.cli.preview_connected_cameras
python -m interfaces.cli.preview_single_camera --stream endoscope.right
python run_acquisition.py --config config/acquisition/default.yaml --duration 300
```

[默认采集配置](config/acquisition/default.yaml) 使用 HWS HDPro1/HDPro2 的输入帧时间和两台腕部 MVS 相机的 `ExposureEnd` 时间。录制前可在 Web「采集」面板检查相机、ADS、磁盘和会话名称。四路视频首帧成功落盘后，平台会显示正在录制。使用「停止并保存」结束会话。

在数据集工作台完成时间对齐，在「视频清洗」确定统一保留区间，然后进行任务标注、Episode 验收及导出。Web「数据目录」可切换会话根目录及采集输出目录。初始浏览目录为 `data/sessions/`，已有 Web 设置和采集配置中的显式输出路径继续生效。其他目录中使用当前采集清单和版本化网格的会话也可通过数据目录面板打开。

```bash
datacollection adjust auto --session data/sessions/<session_name>
python -m interfaces.cli.verify_alignment --session data/sessions/<session_name>
datacollection annotate validate --session data/sessions/<session_name>
datacollection dataset check --session data/sessions/<session_name>
datacollection dataset generate --session data/sessions/<session_name> --source-key <source_key> --episode <accepted_episode_id>
python -m infrastructure.video.images_to_video --session data/sessions/<session_name> --timestamp-overlay
python -m interfaces.cli.collect_calibration --session data/sessions/<calibration_session> --board 9x6 --square-mm 22.5
```

`dataset generate` 使用工作台导出页的来源键和已验收 Episode ID，可重复传入 `--episode`。
`python -m interfaces.cli` 也可运行统一 CLI。采集硬件绑定、曝光时间语义及实机检查见 [采集指南](docs/guides/acquisition.md)。

## 项目结构

```text
.
├── src/
│   ├── domain/              会话、时间轴、对齐、运动学和其他领域规则
│   ├── application/         采集、对齐、评审、标定、标注、Episode、导出和任务用例
│   ├── infrastructure/      设备 SDK、配置加载、文件读写、视频、进程和导出格式实现
│   ├── interfaces/
│   │   ├── cli/              命令行入口、硬件自检、导出回读和视频合成
│   │   └── web/              FastAPI 服务、路由和前端静态文件
│   └── resources/           发行包资源，构建 wheel 时写入配置快照
├── config/
│   ├── acquisition/         默认采集配置和联调示例
│   ├── processing/          对齐和清洗参数
│   ├── exporters/           LeRobot 导出配置
│   └── vocabularies/        标注词表和历史词表
├── docs/                    架构、使用指南、参考资料、报告和归档
├── tools/                   构建钩子和通用 Windows 诊断脚本，均在顶层
├── README.md                安装、使用与项目结构
├── AGENTS.md                模块职责与变更时的维护约定
├── run_acquisition.py       命令行采集入口
├── start_web_platform.bat   Windows Web 启动器
├── pyproject.toml           Python 打包、依赖和命令注册
├── environment.yml          SurgDataColl Conda 环境
└── requirements.txt         pip 依赖清单
```

以下本地目录位于项目根目录，按需创建。会话根目录可在 Web 数据目录面板或采集配置中指定。

| 路径 | 内容 |
| --- | --- |
| `data/sessions/` | 默认会话目录，保存录制数据及关联的对齐、评审、标注和导出产物 |
| `data/calibrations/` | 默认标定输出目录 |
| `data/state/` | Web 设置、停止标记和后台任务状态 |
| `data/cache/` | 可重新生成的 Web 预览缓存 |
| `data/reference/` | 本机留存的 SDK 参考副本 |
| `log/` | Web、采集、相机 worker、后台任务、硬件自检及项目进程的 MVS SDK 日志 |
| `var/tmp/` | Agent 临时文件 |

`data/`、`log/` 和 `var/` 均由 Git 忽略。进一步了解各模块的依赖关系、配置和维护入口，可参阅 [模块划分](docs/architecture/README.md)、[配置说明](config/README.md)、[运行目录](docs/guides/runtime.md)、[工具说明](tools/README.md)和 [开发约定](AGENTS.md)。
