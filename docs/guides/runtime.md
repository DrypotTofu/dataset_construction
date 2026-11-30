# Web 与运行目录

使用 `start_web_platform.bat` 启动，或在已安装发行包的 Python 环境中运行 `python -m interfaces.web.app`。Web 的数据目录面板支持切换到其他磁盘。设置会保存在本机，有效路径在重启后继续使用。

| 内容 | 目录 |
| --- | --- |
| 新安装的默认会话根目录 | `data/sessions/` |
| 标定输出 | `data/calibrations/` |
| Web 服务器和预览预加载日志 | `log/web/` |
| 录制进程与相机 worker 输出 | `log/acquisition/` |
| 后台任务日志 | `log/jobs/` |
| 硬件自检日志 | `log/diagnostics/` |
| 项目进程配置的 MVS SDK 日志 | `log/mvs/` |
| Web 设置和录制停止标记 | `data/state/` |
| 后台任务状态和取消标记 | `data/state/jobs/` |
| Web 预览缓存 | `data/cache/web_preview/` |
| Agent 临时文件 | `var/` |

任务和缓存按数据根目录隔离。浏览旧会话时仍能读取该数据根下已完成的历史任务记录。旧会话中的对齐结果、标注、Episode 输出和原始文件继续按既有结构访问。Web 预览缓存按需生成。

项目的 MVS worker 在 `log/mvs/` 下启动，并在 SDK 提供接口时为进程设置日志目录。海康 SDK 的 Windows 日志服务启用时会忽略进程设置，按照安装目录中 `Service/Log/Path.ini` 指定的位置写入。采集机需要分别检查项目 worker 日志和厂商服务日志。厂商服务配置由现场统一维护。

独立安装 wheel 后，内置配置为只读模板。源码运行可通过 Web 修改仓库采集 YAML 的输出路径。wheel 采集 CLI 可通过 `--config` 传入可编辑的外部 YAML。
