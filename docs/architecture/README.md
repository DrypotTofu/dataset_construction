# 模块划分

```mermaid
flowchart TB
    IO["接口层 · Web / CLI"]
    UC["应用层 · 采集、对齐、标注、Episode、导出与任务"]
    DM["领域层 · 会话契约、时间轴、对齐与运动学"]
    INF["基础设施 · SDK、持久化、视频、任务进程与导出"]
    IO --> UC
    IO --> INF
    UC --> DM
    INF --> DM
    INF --> UC
```

领域模型与规则（含结构化诊断目录 `diagnostics.py` 和中段 95% 采后审查规则 `acquisition_audit.py`）可以脱离文件系统和硬件独立导入。采集会话通过 `DataSource`、写入工厂和状态写入回调访问外部设备及存储。录制控制通过录制句柄协议与进程管理交互。Web 与 CLI 调用同一套对齐、标注、Episode、批量多方案导出和采后审查用例。物理设备、紧凑会话持久化、按源共享的 `by_source` Web 预览缓存、任务进程、导出格式和运行目录由基础设施负责。

代码迁移、已记录的公共契约和本机文件处置分别见 [文件迁移映射](migration-map.md)、[重构基线](migration-baseline.md) 和 [本地 Python 文件清单](local-python-inventory.md)。运行路径与 MVS 日志见 [运行指南](../guides/runtime.md)。
