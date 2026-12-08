# Web 与运行目录

使用 `start_web_platform.bat` 启动，或在已安装发行包的 Python 环境中运行 `python -m interfaces.web.app`。Web 的数据目录面板支持切换到其他磁盘。设置会保存在本机，有效路径在重启后继续使用。

双击启动器时会读取运行中服务的采集配置响应（上限 2 MiB），并校验代码版本。若默认端口已有同版本服务，启动器会直接打开该服务。若被旧版本占用，启动器会提示旧服务的 PID（若可获取），并自动在下一可用端口启动新版服务。启动失败时可查看终端提示和 `log/web/`。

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

常规播放、整段预加载和手动偏移预览共用 `<数据根目录键>/<会话>/by_source/<相机>/w<最大宽度>/<源文件名>.jpg` 下的 Web 预览缓存。同一源图像不因对齐版本或预览草稿改变而重新编码；缓存统计和清理仍按会话进行。

重建对齐完成后，工作台会显示质量门禁结果和版本是否激活。因覆盖率下降而未激活的版本可在工作台填写理由后激活。机器人覆盖不足、无有效参考图像等硬条件仍会阻止激活。强制激活保留 `quality_ok: false`，并把操作理由写入会话的 `alignment/adjustments.jsonl`。当前版本及其激活状态由 `alignment/current.json` 记录。

自动基线和手工版本分别存放在 `alignment/auto/` 和 `alignment/revisions/vNNNN/`。每版只有 `grid.csv` 和 `meta.json`；先看后者的 `summary` 排查覆盖率、失败项和偏移。时间轴按需从网格重建。手工版本的完整配置在 `alignment/profiles.json` 按哈希共享，列出版本时恢复原有 API 字段。除当前版本外，保留最新五个非激活版本以及 redo 仍引用的版本。

`annotations/annotations.json` 是权威标注，`annotations/history/` 保留最近五份快照。`annotations/workbench/state.json` 的 `summary` 是上次写入时的排障快照；该文件还保存对齐审核、清洗、质量检查、人工审核和最近十条操作摘要。读取旧版分文件不会写回；下一次工作台写入才合并。旧版内容哈希质量报告可查看，但应重新检查后再导出。

录制输入、网格和导出前的帧一致性使用文件大小和纳秒修改时间，不是防篡改校验。仅改动图片而不改元数据不会触发全会话扫描；重新执行质量检查可刷新报告，导出前另行核对选中 Episode 的引用帧。

内窥镜帧对与腕机帧对按时间顺序一对一关联，时间差上限为 33 ms。优先保留最多的匹配，其次最小化时间差总和。预览有效率按实际播放位置计算，缺少配对时相应画面显示缺帧。机器人状态以腕机帧对的参考时刻选取，人工调整仅重配内窥镜帧对。按帧调整按配置帧率累计，提交时取整到 0.001 ms。

`datacollection adjust apply` 在完成重建并写盘后输出 JSON，默认退出码为 `0`。脚本可加 `--fail-on-quality`，让质量未通过的重建返回 `3`。需要强制应用时使用 `--force --force-reason "复核理由"`，也可在 `adjust activate --revision N` 时使用这两个选项。

固定三相机对齐表、会话根目录的行号标注、旧版合并机器人位姿 CSV 和 `_web_logs` 下的旧任务记录已退役。旧文件留在原位置，需要时可从归档读取。当前会话的相机角色由 `session.json` 的 `capture_streams` 声明，机器人位姿按臂存放在 `robot_pose/robot_pose_arm<N>/twincat_poses.csv`。

项目的 MVS worker 在 `log/mvs/` 下启动，并在 SDK 提供接口时为进程设置日志目录。海康 SDK 的 Windows 日志服务启用时会忽略进程设置，按照安装目录中 `Service/Log/Path.ini` 指定的位置写入。采集机需要分别检查项目 worker 日志和厂商服务日志。厂商服务配置由现场统一维护。

独立安装 wheel 后，内置配置为只读模板。源码运行可通过 Web 修改仓库采集 YAML 的输出路径。wheel 采集 CLI 可通过 `--config` 传入可编辑的外部 YAML。

## 导出目录与 Web API

导出设置保存在 `data/state/web_settings.json`。未显式设置 `export_root` 时，有效路径随会话根目录变化，默认为 `<sessions_root>/_exports`。显式路径在切换数据目录后保持不变，除非勾选「同步导出目录」（`sync_export: true`）。「默认 _exports」按钮将当前数据目录下的 `_exports` 填入输入框，点击「保存」后将其设为显式路径。

侧边栏「批量导出」默认勾选所有可导出的会话。按任务筛选时，「全选可导出」选中当前筛选结果，汇总仍包含其他任务中已勾选的会话；「取消全选」清除全部选择。可同时选择多个导出方案，并在弹窗中查看任务进度、日志和结果目录。工作台「生成数据集」仅选默认方案且使用会话目录时，仍写入 `dataset_export/<version>`；指定其他方案或多选时使用自定义导出根目录，默认填入设置中的有效路径。

| 方法和路径 | 请求 | 成功响应 |
| --- | --- | --- |
| `GET /api/settings` | — | 原有设置及 `export_root`、`effective_export_root`、`recent_export_roots`（最新在前，最多 8 项）。 |
| `PUT /api/settings/root` | `{path, sync_acquisition?: bool, sync_export?: bool}`（两个开关默认为 `false`） | 更新后的设置。`sync_export: true` 将显式导出目录设为 `<新会话根目录>/_exports`。 |
| `PUT /api/settings/export` | `{path: string}` | 更新后的设置；目录不存在时创建。空路径或文件路径返回 422。 |
| `GET /api/export/schemes` | — | `{schemes: Scheme[]}`。方案字段：`id`、`name`、`description`、`format`、`format_version`、`episode_granularity`、`instruction_level`、`on_invalid`、`video_codec`。 |
| `GET /api/export/candidates` | — | `{candidates, effective_export_root, batch_name}`。仅允许选择 `eligible: true` 的会话。 |
| `POST /api/export/batch` | `{sessions: string[], schemes: string[], out_root?: string, batch_name?: string}` | 返回 202 和后台任务。发送候选会话的 `name` 和方案的 `id`；两个数组均不能为空。写入 `<out_root 或 effective_export_root>/<batch_name 或 batch_YYYYMMDD_HHMMSS>`。 |
| `GET /api/v1/sessions/{name}/workbench/export` | — | 原有生成计划及 `schemes: Scheme[]`、`export_root`（有效路径）。 |
| `POST /api/v1/sessions/{name}/workbench/export` | `{key: source_key, episodes: string[], schemes?: string[], out_root?: string}` | 返回 202 和后台任务。仅传 `key` 和 `episodes` 时保持原有输出行为；指定根目录或方案时写入 `<out_root 或有效导出根目录>/<name>/batch_YYYYMMDD_HHMMSS`。 |

候选会话字段包括 `name`、`eligible`、`reason`、`acceptance_methods`、`task_id`、`task_instruction`、`n_samples`、`episode_count`、`subtask_count`、`fps`、`source_key`、`episode_ids`、`alignment_revision`、`annotation_revision`、`warnings_count`。缺失的元数据可能为 `null`。`episode_ids` 须与对应的 `source_key` 一起使用；`acceptance_methods` 可包含 `acceptance`（常规通过）和 `human_review`（人工审核通过）。

使用返回的任务 `id` 轮询 `GET /api/pipeline/{id}/status`。`status` 为 `running`、`done` 或 `error`，界面显示 `stage`、`progress` 和 `error`。通过 `GET /api/pipeline/{id}/log` 查看日志，通过 `POST /api/pipeline/{id}/cancel` 请求取消。与录制冲突或单会话选择已过期时返回 409；批量选择无效时返回 422。202 只表示任务已受理，后台仍需核对帧摘要、数据格式兼容性和官方回读结果。

方案导出成功后，任务状态返回 `out`，即包含 `batch_report.json` 的绝对目录。Web 可调用 `POST /api/fs/reveal`，传入 `{path: out}`，在本机资源管理器中打开该目录。

CLI 批量导出时，单独使用 `--out` 指定最终目录；与 `--batch-name` 一起使用时，`--out` 指定批次目录的上一级。未提供 `--out` 时，批量导出使用已配置的导出根目录（否则为 `<root>/_exports`）和自动生成的批次名。导出不会覆盖非空目录。`batch_report.json` 随批次原子发布，汇总各方案结果；`<scheme>/export_report.json` 记录跳过的区间和回读结果；`<scheme>/episode_ir/manifest.json` 将会话与 Episode ID 映射到编号的 IR 目录。没有有效 Episode 的方案标记为 `skipped`，不生成对应格式的数据集。将受支持格式的新方案加入 `config/exporters/*.json` 后，Web 会自动列出，无需新增 API 路由或 CLI 参数。
