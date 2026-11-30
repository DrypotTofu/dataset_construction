# VLGP 重构 P4：标注、Episode IR 与数据集导出（后端）

- 日期：2026-11-20
- 对应执行方案：P4-01 ～ P4-08（P4-01 前端编辑器未完成）
- 结论：**后端闭环完成；前端片段编辑与官方 LeRobot 回读未在本环境执行**
- 测试：`tests/integration/test_annotation_episode.py` 6 项、`tests/unit/test_state_action.py` 8 项
- 代码：`src/vlgp/{annotations,episodes,datasets}/`

---

## 1. 标注 v2 与迁移（P4-01/P4-02 后端）

### 1.1 存储

- **新文档**：`<session>/annotations/annotations.json`（方案 6.7 布局），
  `schema_version=2`，片段为 `[start_ns, end_ns)`；
- **旧文档**：根目录 `annotations.json` 原样保留，PyQt5 / 旧 Web 继续可用；
  迁移“只读旧、写新”，可回退；
- 保存时做乐观并发：`base_revision` 与当前 revision 不一致抛 `AnnotationConflict`；
  历史版本写 `annotations/history/vNNNN.json`。

### 1.2 迁移

`AnnotationRepository.read_or_migrate(write=False)`：

- 用旧对齐表 `camera_anchor_alignment.csv` 的 `anchor_timestamp_ns_plc` 建立
  row→ns 映射（整数解析，避免 float 精度损失）；
- 旧 `trim` / `segments[].start_row/end_row` 转成 ns 区间；
- 指令文本从旧标注取快照，`instruction_id` 由词表模板定位；
- 输出迁移报告：迁移段数、跳过段及原因、step_ns、warnings；
- 没有可用对齐表时**拒绝迁移**（`AnnotationError`），不静默猜测。

### 1.3 词表与校验

- `config/vocabularies/task_vocabulary.json`：与 T15 YAML 等价的 JSON 词表，
  状态仍为 `placeholder`；
- `Vocabulary`：路径查询、指令模板、`instruction_id_for()`、`resolve_instruction()`；
- `validation.py`：区间重叠/越界/空指令/词表路径/指令 id，可选全覆盖检查；
- CLI：`python -m vlgp.cli annotate migrate --session ... --write`、
  `annotate validate --session ...`；Web：`/api/v1/.../annotations/v2`。

---

## 2. Episode IR（P4-03）

`src/vlgp/episodes/ir.py`：

```text
EpisodeIR
├── episode_id / session_id / task_id / instruction_id / instruction
├── start_ns / end_ns / reference_timeline_id
├── alignment_revision / annotation_revision / config_hash / code_version
├── spec（task/subtask、instruction_level、on_invalid、chunk_steps...）
├── state_spec / action_spec（名称、维度、dtype、单位、坐标系）
├── samples[]：状态、动作、动作 chunk、active_mask、valid、质量标记、帧引用
└── metadata / quality
```

IR 保留来源 session、每个相机帧的 `filename/source_sample_id/source_timestamp`，
外部格式（LeRobot/Open-H）由 exporter 派生，不反向约束 IR。

---

## 3. 状态/动作与 EpisodeBuilder（P4-03/P4-04）

`state_action.py`（纯 numpy，**去掉 scipy 依赖**）：

- 状态 32 维：4 臂 ×（基座位置 3 + 四元数 wxyz 4 + 夹爪 1）；
- 动作 40 维：4 臂 ×（镜系 delta_pos 3 + 局部系 delta_rot_6d 6 + jaw 1）；
- `delta_rot_6d = first_two_columns(R(q_t)^T R(q_{t+1}))`，与 T16 决策一致；
- `jaw = clip((angle - JAW_LO)/(JAW_HI - JAW_LO), 0, 1)`；
- `active_mask`：chunk 内位置 >0.05 mm 或旋转 >0.1°，用 6D 重构旋转矩阵后取角，
  零向量不再误判为 90°。

`EpisodeBuilder.build(rows, document, ...)`：

| 配置 | 行为 |
|---|---|
| `episode_granularity=task` | 一个 session/标注跨度一个 episode，指令取 session task |
| `episode_granularity=subtask` | 每个 segment 一个 episode，指令取 subtask（或按 `instruction_level` 取 task） |
| `on_invalid=reject` | 区间存在无效样本则跳过并记录原因（默认） |
| `on_invalid=quarantine` | 丢弃无效行后重建 chunk |
| `on_invalid=keep_with_mask` | 保留并置 `valid=false` |
| chunk | 未来 60 步（可配）；尾部不足整 chunk 的样本丢弃并记录 |

CLI：

```bash
python -m vlgp.cli annotate migrate --session sessions/x --write
python -m vlgp.cli episode build --session sessions/x \
  --granularity subtask --instruction-level subtask --chunk-steps 10 \
  --out sessions/x/episodes
```

输出：`ir.json`、`state.csv`、`action.csv`、`action_chunks.npy`、
`validation.json`、`manifest.json`。

---

## 4. 无效值策略（P4-06）

`src/vlgp/datasets/validation.py`：

- `scan_invalid()` 扫描 state/action/chunk 中的 NaN/Inf 并给出具体字段名；
- `reject`：抛 `InvalidDataError`，错误信息含 episode、样本号、字段；
- `quarantine`：删除受影响样本并记录数量；
- `keep_with_mask`：保留样本、`valid=false`；
- **所有新代码路径不再调用 `nan_to_num`**（旧 `export_lerobot.py` 的 NaN→0 行为
  未修改，属于 legacy 兼容层，迁移到新 exporter 后不再使用）。

---

## 5. 导出器（P4-05/P4-07/P4-08）

### 5.1 LeRobot v3 exporter

`datasets/exporters/lerobot_v3.py`：

- 由 `EpisodeIR` 驱动，保留官方 `LeRobotDataset.create/add_frame/save_episode/
  save_episode_tasks/finalize`；
- 先 `plan()` 产出 features/tasks/episodes/policy report，再执行；
- 图像用 Pillow 读为 RGB（不依赖 cv2），避免 BGR/RGB 交换；
- `verify_roundtrip()` 用官方 loader 检查帧数、features、tasks。

**未执行**：本机未安装 `lerobot`/torch，无法实际写数据集或官方回读。`plan()` 与
无效策略已由测试覆盖；现场安装 `lerobot==0.4.4` 后需补一次真实回读。

### 5.2 Open-H

`datasets/exporters/open_h.py`：独立导出器，输出
`open_h_episodes.jsonl`（language/observations/actions/chunks/provenance）。
明确标注为“目标样例映射”，未声称与某个未验证的官方 writer 完全一致；
不与 LeRobot 共享格式假设。

---

## 6. 测试结果

| 用例 | 结果 |
|---|---|
| 旧标注迁移、写入 v2、任务/片段/指令正确 | PASS |
| 迁移后校验（词表路径、区间） | PASS |
| `base_revision=0` 再次保存 → 冲突 | PASS |
| task 粒度：1 episode、80 样本、32/40 维、60 步 chunk | PASS |
| subtask 粒度：2 episodes、各自指令 id | PASS |
| 无效行 + reject → 构建拒绝并给原因 | PASS |
| LeRobot plan features/tasks 正确 | PASS |
| NaN → reject 抛错、quarantine 删除 1 样本 | PASS |
| Open-H 映射 observations/actions/language | PASS |

---

## 7. 偏差 / 遗留

1. **P4-01 前端标注编辑器未实现**：`app.js` 已改为保存时**保留**已有
   `annotations.segments`（原先固定发送 `[]`，会清空 PyQt5/旧标注写的片段），
   但新增/编辑片段的时间轴 UI 仍未实现；v2 编辑器待前端拆分后落地。
   旧 UI 的 trim/status 行为不变。
2. **LeRobot 官方回读未跑**：环境缺 `lerobot`；`plan()`、特征维度、无效策略已测。
3. **Parquet**：无 pyarrow，episode 中间产物用 CSV/NPY；LeRobot 写入仍由官方 API
   生成 parquet。
4. **Episode 构建入口**：验收时新 `EpisodeBuilder` 已独立实现
   状态、动作和 chunk。旧 CLI 随后下线，当前由 `vlgp.cli episode build` 调用。
5. **task 映射**：旧 `session_meta.task_type`（如 `needle_touching`）与词表 id
   （`needle_passing`）不一致时，迁移保留原 task_id 并给出 warning；需 PM 定稿
   映射表。
6. **Open-H** 仍是样例映射，未接官方 loader。

---

## 8. 验收对应（12.3）

| 必过用例 | 状态 |
|---|---|
| task/subtask 粒度 episode 数与指令映射正确 | ✅ 自动测试 |
| LeRobot 官方加载器回读 | ⚠️ 环境缺依赖，待现场 |
| 无效状态不会静默转零 | ✅ 新链路 reject/quarantine/mask |
| 重新对齐后旧 episode/导出标记过期 | ✅ `stale.json`（UI 提示待做） |
| CLI 与 Web 同配置输出一致 | ✅ 共用服务；Web 路由未在本环境启动验证 |
