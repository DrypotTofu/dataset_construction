# Web 与运行目录

使用 `start_web_platform.bat` 启动，或在已安装发行包的 Python 环境中运行 `python -m interfaces.web.app`。Web 的数据目录面板支持切换到其他磁盘。设置会保存在本机，有效路径在重启后继续使用。

| 内容 | 目录 |
| --- | --- |
| 新安装的默认会话根目录 | `data/sessions/` |
| 标定输出 | `data/calibrations/` |
| Web 服务器日志 | `var/logs/web/` |
| 录制进程与相机 worker 输出 | `var/logs/acquisition/` |
| Web 设置和录制停止标记 | `var/state/` |
| 后台任务状态和取消标记 | `var/state/jobs/` |
| 后台任务日志 | `var/logs/jobs/` |
| Web 预览缓存 | `var/cache/web_preview/` |
| 自动化测试的临时目录 | `var/tmp/tests/` |
| 可重建安装与打包工作目录 | `var/tmp/wheel/` |

任务和缓存按数据根目录隔离，可通过 `DATACOLLECTION_VAR_DIR` 将运行目录放到容量足够的磁盘。浏览旧会话时仍能读取该数据根下已完成的历史任务记录。旧会话中的对齐结果、标注、Episode 输出和原始文件继续按既有结构访问。Web 迁移后的预览缓存会按需生成。

项目的 MVS worker 在 `var/logs/mvs/` 下启动，并在 SDK 提供接口时为进程设置日志目录。海康 SDK 的 Windows 日志服务启用时会忽略进程设置，按照安装目录中 `Service/Log/Path.ini` 指定的位置写入。采集机应分别检查 worker 日志和厂商服务日志。厂商服务路径影响同机器上的其他 MVS 程序，现场统一维护。

独立安装 wheel 后，内置配置为只读模板。源码运行可通过 Web 修改仓库采集 YAML 的输出路径。wheel 采集 CLI 可通过 `--config` 传入可编辑的外部 YAML。
