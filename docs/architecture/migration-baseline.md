# 重构基线与公共契约

- SurgDataColl 全量离线基线为 194 项通过。Windows 上的 Web、进程和任务用例需要本机回环权限。
- 6 个离线前端探针通过。实时 batch-bin 探针使用指定会话和 Web 服务，另行运行。
- Web OpenAPI 基线含 70 条路径。保持 HTTP 方法、状态码、字段及静态资源 URL。Web 数据根目录可持久化并切换。
- 保持采集参数 `--config`、`--duration`、`--name` 和手动采集的原有参数，以及统一 CLI 的 `manifest`、`adjust`、`annotate`、`episode`、`export`、`dataset` 命令。
- 保持配置内容和覆盖顺序、会话目录格式、v1 数据读取、版本修订、任务取消以及导出配置透传。
- 保持发行包名称 `datacollection`。Python 导入路径和子进程模块从 `datacollection.*` 切换到新顶级包，见[文件迁移映射](migration-map.md)。
- 检查同级 `E:\AI4Surg\dataset` 项目中的 Python 引用，未发现旧导入。组织外部消费方无法从当前工作区核实。
- 已保存既有两个本地会话的 18,776 个文件 SHA-256 基线。重构期间保留其存储位置。Web 缓存和日志不计入文件哈希清单。
- 本机脚本和旧 wheel 安装产物见[本地 Python 文件清单](local-python-inventory.md)。

## 最终验收

- SurgDataColl 全量 196 项测试通过，包括采集进程树强杀、Workbench 导出参数透传、分层依赖和历史任务读取。6 个离线前端探针通过。
- 采集和统一 CLI 入口可运行。源码和独立 wheel 安装均通过本机 Web 启动测试。前端静态资源、默认采集配置顺序和 70 条 OpenAPI 路径通过核对，预览接口的说明更新为新缓存路径。
- wheel 共包含 14 份配置，逐文件与 `config/` 内容一致。可编辑安装和从 sdist 重建 wheel 均已验证。
- 原有两个会话的 18,776 个文件 SHA-256 与迁移前一致，目录位置保持原样。
- 实机预检成功获取四路 1280×720 画面并读到 TwinCAT ADS。重构前后各运行一次 12 秒独立录制，两路 MVS 均为 30 Hz，HWS 双目均约 7.2 Hz。两份实机录制分别交给新旧实现计算，网格数据、统计和质量结果的 SHA-256 全部一致。两份采集的对齐覆盖率分别为 98.9% 和 40.2%，后者被原有质量门槛拒绝。
- 测试与实机记录位于本机 `var/logs/tests/`，实机录制写入隔离目录。保留了 Windows 仍占用的少量旧 Web 测试产物。
