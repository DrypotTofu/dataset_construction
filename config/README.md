# 配置

此目录是源码运行时可编辑配置的权威来源。构建 wheel 时把 YAML 和 JSON 逐文件复制到安装包的 `resources/configs/`。本地运行优先读取仓库配置，wheel 读取安装的只读快照。

| 目录 | 用途 |
| --- | --- |
| [acquisition/default.yaml](acquisition/default.yaml) | 生产四路视频和 TwinCAT 采集 |
| [acquisition/examples/](acquisition/examples/) | 采集配方和硬件联调示例 |
| [processing/alignment_default.json](processing/alignment_default.json) | 时间对齐、质量阈值、清洗相关处理参数 |
| [exporters/](exporters/) | LeRobot Task 和 Subtask 导出参数 |
| [vocabularies/](vocabularies/) | 工作台任务词表和供现有标注锁定的历史版本 |

采集时用 `--config` 选择 YAML，用 `--name` 临时覆盖会话名称。未设置采集输出目录时，默认使用 `data/sessions/`。生产 YAML 中保留现场显式路径。

处理与导出从内置默认参数开始，依次叠加会话已有的处理覆盖项、选择的处理文件和显式参数。各流程的选项见 `datacollection <命令> --help`，硬件字段见 [采集指南](../docs/guides/acquisition.md)。
