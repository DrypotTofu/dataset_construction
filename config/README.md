# 配置

此目录是源码运行时可编辑配置的权威来源。构建 wheel 时把 YAML 和 JSON 逐文件复制到安装包的 `resources/configs/`。本地运行优先读取仓库配置，wheel 读取安装的只读快照。

| 目录 | 用途 |
| --- | --- |
| [acquisition/default.yaml](acquisition/default.yaml) | 生产四路视频和 TwinCAT 采集 |
| [acquisition/examples/](acquisition/examples/) | 采集配方和硬件联调示例 |
| [processing/alignment_default.json](processing/alignment_default.json) | 时间对齐、质量阈值、清洗相关处理参数 |
| [exporters/](exporters/) | 导出方案注册目录；内置 LeRobot Task 和 Subtask 方案 |
| [vocabularies/](vocabularies/) | 工作台任务词表和供现有标注锁定的历史版本 |

采集时用 `--config` 选择 YAML，用 `--name` 临时覆盖会话名称。未设置采集输出目录时，默认使用 `data/sessions/`。生产 YAML 中保留现场显式路径。

导出方案使用 `exporters/*.json`：`dataset` 指定已支持格式的参数，可选 `scheme` 指定唯一 `id`、显示名 `name` 和 `description`。没有 `scheme` 时使用文件名（不含扩展名）作为 ID。CLI 和 Web 自动发现新增文件，旧的 `--profile` 用法不变。方案导出始终使用单步动作。

工作台和统一 CLI 从内置默认参数与 `processing/alignment_default.json` 读取处理配置。显式提供的处理文件覆盖默认参数，会话的采集配置继续提供名义帧率和参考时刻到最近机器人状态的最大允许距离 `max_match_gap_ms`。机器人状态和姿态从同一条原始记录读取。相机帧与参考时间的距离上限为 33 ms。工作台和 `dataset` 命令使用单步动作，配置中的 `chunk_steps` 字段留供旧配置兼容。各流程的选项见 `datacollection <命令> --help`，硬件字段见 [采集指南](../docs/guides/acquisition.md)。

质量验收按区间统计相机帧复用。任一路相机复用区间内上一行的原始帧，本行计一次，以区间总行数为分母。单个子任务区间的上限为 10%，整个 Episode 的上限为 5%，超出上限会阻止常规验收通过。仅有复用率超限的可构建 Episode 可以通过人工审核进入导出，超限记录随 Episode IR 保存。

人工相机调整只改变内窥镜帧对的公共偏移。自动和手动对齐都按整段检查机器人状态覆盖率，默认要求 99%。人工调整另外检查整体覆盖率，相对基线允许下降的幅度由 manual.max_coverage_drop 配置。
