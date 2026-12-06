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

任务和缓存按数据根目录隔离，Web 预览缓存按需生成。平台从当前状态目录读取后台任务，从会话的 `alignment/` 读取版本化网格，从 `annotations/annotations.json` 读取纳秒标注。

重建对齐完成后，工作台会显示质量门禁结果和版本是否激活。因覆盖率下降而未激活的版本可在工作台填写理由后激活。机器人覆盖不足、无有效参考图像等硬条件仍会阻止激活。强制激活保留 `quality_ok: false`，并把操作理由写入会话的 `alignment/adjustments.jsonl`。当前版本及其激活状态由 `alignment/current.json` 记录。

内窥镜帧对与腕机帧对按时间顺序一对一关联，时间差上限为 33 ms。优先保留最多的匹配，其次最小化时间差总和。预览有效率按实际播放位置计算，缺少配对时相应画面显示缺帧。机器人状态以腕机帧对的参考时刻选取，人工调整仅重配内窥镜帧对。按帧调整按配置帧率累计，提交时取整到 0.001 ms。

`datacollection adjust apply` 在完成重建并写盘后输出 JSON，默认退出码为 `0`。脚本可加 `--fail-on-quality`，让质量未通过的重建返回 `3`。需要强制应用时使用 `--force --force-reason "复核理由"`，也可在 `adjust activate --revision N` 时使用这两个选项。

固定三相机对齐表、会话根目录的行号标注、旧版合并机器人位姿 CSV 和 `_web_logs` 下的旧任务记录已退役。旧文件留在原位置，需要时可从归档读取。当前会话的相机角色由 `session.json` 的 `capture_streams` 声明，机器人位姿按臂存放在 `robot_pose/robot_pose_arm<N>/twincat_poses.csv`。

项目的 MVS worker 在 `log/mvs/` 下启动，并在 SDK 提供接口时为进程设置日志目录。海康 SDK 的 Windows 日志服务启用时会忽略进程设置，按照安装目录中 `Service/Log/Path.ini` 指定的位置写入。采集机需要分别检查项目 worker 日志和厂商服务日志。厂商服务配置由现场统一维护。

独立安装 wheel 后，内置配置为只读模板。源码运行可通过 Web 修改仓库采集 YAML 的输出路径。wheel 采集 CLI 可通过 `--config` 传入可编辑的外部 YAML。
