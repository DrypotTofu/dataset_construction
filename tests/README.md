# 测试分层与运行方式（重构 P0）

执行方案 12.1 要求把现有探针脚本整理成可分层运行的测试资产。本目录只放
**可脱离硬件运行**的确定性测试；真实设备探针仍保留在 `tools/probes/`，
并在 `tests/hardware/` 下按需扩展（默认不进普通 CI）。

## 分层

| 目录 | 内容 | 依赖 |
|---|---|---|
| `tests/unit/` | 领域契约、配置、原子 IO、任务、状态/动作数学 | 标准库 + numpy |
| `tests/contract/` | v1 manifest / 旧标注 / 新模块入口 / 计划示例 schema | 标准库 |
| `tests/integration/` | v1 session → manifest、人工偏移 preview/rebuild、标注 → Episode、CLI、Web 和官方 LeRobot 回读 | SurgDataColl 环境中的 FastAPI、HTTPX、PyArrow、LeRobot 0.4.4 等 |
| `tests/regression/` | 原始数据哈希不变（重建前后） | 标准库 |
| `tests/hardware/` | 真机相机/采集卡/PLC（单独验收） | 硬件 + pyads/opencv |

`tests/fixtures/synth_session.py` 生成确定性的 v1 目录 session（三相机或双目
+ 腕部 + 四臂机器人），不依赖真实数据；`tests/support.py` 把临时目录放在
`var/tmp/tests/`（沙箱环境无法在平台临时目录下建子目录）。

## 运行

```bash
# 全量（不含 hardware）
python tests/run_tests.py --verbose

# 单层 / 单模块
python -m unittest discover -s tests/unit -t . -v
python -m unittest tests.integration.test_adjuster -v
```

完整测试请使用从 `environment.yml` 创建的 SurgDataColl 环境。runner 会自动把仓库
`src/` 放进 `PYTHONPATH`。单独运行模块时需自行设置该路径。

`python tests/run_tests.py --pattern test_offline_web.py -v` 会在新 Python
进程中禁止导入 `pyads`，验证 Web 离线接口、Episode 构建和导出，并在采集入口
模拟缺少包和 DLL 的错误。Windows 受限沙箱需允许测试进程使用本机回环，供
FastAPI 测试客户端的事件循环使用。真实 TwinCAT 探针需在采集机另行运行。

## 前端状态回归（无需浏览器）

```bash
node tools/probes/check_acq_live_preview.mjs
node tools/probes/check_camera_views.mjs
node tools/probes/check_dom_ids.mjs
node tools/probes/check_fragment_interactions.mjs
node tools/probes/check_frontend_state.mjs
node tools/probes/check_ui_logic.mjs
```

覆盖请求序号、预览草稿门、全局 JobStore、会话刷新事件、602 行时间轴末端标签、
采集自检指纹等；详见 `../docs/archive/previous-layout/VLGP_前端状态一致性与竞态修复_20261122.md`。

## 约定

- 测试只向隔离的临时目录写入；统一用 fixture + `var/tmp/tests/`。
- 断言优先使用契约字段（ns、stream_id、revision），不要断言临时目录绝对路径。
- 新增测试：优先 `unit`；跨模块闭环放 `integration`；原始数据不可变放 `regression`。
