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

Windows 上双击 [start_web_platform.bat](start_web_platform.bat)。启动器优先使用 `SurgDataColl`，在 Web 服务就绪后打开浏览器。默认端口为 8765，已有同版本服务时会打开该服务。若端口被旧版本服务占用，启动器会提示并改用下一可用端口。可通过 `DATACOLLECTION_PYTHON` 指定解释器。更新或退出前，在 Web 面板停止正在进行的录制，再按 Ctrl+C 结束服务。

```bash
python -m interfaces.web.app --host 127.0.0.1 --port 8765
python -m interfaces.cli.hardware_preflight --full --reserve-minutes 2
python -m interfaces.cli.preview_connected_cameras
python -m interfaces.cli.preview_single_camera --stream endoscope.right
python run_acquisition.py --config config/acquisition/default.yaml --duration 300
```

[默认采集配置](config/acquisition/default.yaml) 使用 HWS HDPro1/HDPro2 的输入帧时间和两台腕部 MVS 相机的 `ExposureEnd` 时间。录制前可在 Web「采集」面板检查相机、ADS、磁盘和会话名称。四路视频首帧成功落盘后，平台会显示正在录制。使用「停止并保存」结束会话后，系统会自动审查录制时间轴中间 95%（首尾各去 2.5%）的相机与机器人数据完整性并将结果写入 `session.json["capture_audit"]`；发现连丢 ≥ 2 帧、机器人断流或图像缺失时保留已录数据并给出结构化报错，侧边栏同步标出「采审异常」。

在数据集工作台完成时间对齐，在「视频清洗」确定统一保留区间，然后进行任务标注、Episode 验收及导出。Web「数据目录」可切换会话根目录及采集输出目录。初始浏览目录为 `data/sessions/`，已有 Web 设置和采集配置中的显式输出路径继续生效。其他目录中使用当前采集清单和版本化网格的会话也可通过数据目录面板打开。

在 Web「数据目录」可设置数据集导出目录（未设置时使用 `<数据目录>/_exports`）。通过侧边栏「批量导出」导出多个已通过审核的会话，或在工作台「生成数据集」导出当前会话中已通过审核的 Episode；两处都可同时勾选多个方案，如 `lerobot_task`、`lerobot_subtask`。

自动对齐以 Arm1、Arm3 腕机帧对为主轴。两路都有软触发记录时，按曝光开始时间锁定帧对，参考时间取两路曝光起止四个时间戳的平均值。其余会话先求每帧的曝光中点，再按中点锁定帧对并取两路中点的平均值。内窥镜左右目按主机到帧时间锁定成对，并取两路到帧时间的平均值。各时间统一映射到 PLC 时钟，腕机参考时刻选择最近的机器人状态，内窥镜帧对按参考时间有序、一对一匹配。人工复核只能共同平移两路内窥镜时间，之后重建跨组匹配；手动偏移预览仅刷新双目内窥镜并按源图像复用整段预加载缓存，自动由播放头向两侧预热当前预览窗口。旧对齐结果需重新运行自动对齐；两种腕机配对方式都需要曝光起止记录。

标准示范在任务标注中可用「按顺序分割」，在每个后续子任务的第一帧放分割点，再生成区间；支持拖动分割点吸附到播放头或参考线、在任意两分割点间插入新点（自动顺延编号）以及 `M`/`Backspace` 快捷键。视频展示、机械臂状态与标注工作台三大区域支持独立收起展开与图钉吸顶固定，顶栏提供一键「标注同屏」布局。标注顶部支持设置整段任务结果与新子任务默认预标记，并通过子任务批量标记面板多选（支持 `Shift+点击` 连选）设置成功/失败与错误恢复标记（单步 `Ctrl+Z` 撤销）。标注文件通过 `outcome` 和 `recovery_start_ns` 保存这些可选字段，数据集输出的 `episode_ir/` 保留这些标签供评估和筛选。词表的标准初始条件仅供查阅，单条示范的可选起始备注记录实际差异。

工作台和 `dataset` 命令按单步导出。每个样本包含当前帧的图像、机器人状态及从当前状态到下一状态的动作。保留区间的末帧用于计算最后一步动作。Episode IR 保存原始参考时间和逐帧动作，供后处理使用。质量验收的「人工审核通过」在 `annotations/workbench/state.json` 中记录审核人、时间和区间。人工审核可豁免 Episode 或子任务的帧复用超限，但不能豁免图像文件缺失等其他系统错误。生成页会显示人工已通过但无法构建或有其他阻塞错误的 Episode。

质量验收、生成数据集和时间对齐使用带错误码、处理建议和可展开技术详情的诊断卡片。质量报告已更新至版本 6；已有会话需重新运行「系统检查」生成新报告，无需改动原始录制数据。

```bash
datacollection adjust auto --session data/sessions/<session_name>
python -m interfaces.cli.verify_alignment --session data/sessions/<session_name>
datacollection annotate validate --session data/sessions/<session_name>
datacollection session audit --session data/sessions/<session_name> --no-write
datacollection dataset check --session data/sessions/<session_name>
datacollection dataset generate --session data/sessions/<session_name> --source-key <source_key> --episode <accepted_episode_id>
datacollection dataset batch-export --root data/sessions --scheme lerobot_task --scheme lerobot_subtask --out D:/exports --batch-name reviewed
python -m infrastructure.video.images_to_video --session data/sessions/<session_name> --timestamp-overlay
python -m interfaces.cli.collect_calibration --session data/sessions/<calibration_session> --board 9x6 --square-mm 22.5
```

`dataset generate` 使用工作台导出页的来源键和已验收 Episode ID，可重复传入 `--episode`。
批量导出默认选取根目录下有当前验收记录的会话；可重复传入 `--session` 限定范围。单会话也可重复传入 `--scheme` 生成同一版本下的多个方案。详见[导出目录与 Web API](docs/guides/runtime.md#导出目录与-web-api)。
LeRobot 导出在 `lerobot/videos/` 保存训练读取的 MP4，并在 `lerobot/images/` 按相机和 Episode 保存编码前的逐帧 PNG。两份媒体都会占用磁盘空间。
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
