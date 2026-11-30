# datacollection 典型问题排查与修复记录

> 日期：2026-11-22
> 适用范围：多模态数据采集、时间轴校正、标注、Episode 构建与数据集导出平台
> 本文记录本轮实际出现的问题、定位证据、修复方式和复验结果，作为后续现场部署与维护的排查入口。

## 1. 当前环境与验收状态

本轮实际使用的主要环境：

- Windows 64 位；
- SurgDataColl Python 3.11.18，64 位；
- `pyads 3.6.0`；
- MVS SDK Development / Runtime 4.9.0.3；
- MVS 客户端 5.1.1；
- 双目内窥镜：HDPro1、HDPro2；
- 腕部相机：两台 MV-CS032-60GC；
- TwinCAT ADS：`169.254.226.99.1.1:851`。

最终验证结果：

- 完整 Python 回归测试：**107/107 通过**；
- 两套前端 Node 逻辑探针：**PASS**；
- 四路相机取帧自检：**通过**；
- ADS 实际 PLC 连接与符号读取：**通过**；
- 磁盘预留和会话目录检查：**通过**。

注意：自检通过证明 SDK、设备连接和取帧链路可用，不等同于腕机画面质量、长时采集稳定性或完整数据集已经验收。

## 2. 典型问题快速索引

| 现象 | 直接原因 | 处理位置 |
|---|---|---|
| 启动器显示 `服务器已退出 (exit code 3)` | 已有服务占用 8765，第二实例绑定端口失败 | 第 3 节 |
| 改名后旧命令无法使用 | Python 包、CLI、环境变量需要整体迁移 | 第 4 节 |
| 新版会话提示缺少 `endoscope_right.filename` | 旧版对齐表遮蔽了新版网格 | 第 5 节 |
| 两路腕机同时提示找不到 `MvCameraControl.dll` | Runtime 缺失，或公共 Runtime 未进入加载逻辑 | 第 6 节 |
| 提示找不到 `TcAdsDll.dll`，但文件实际存在 | pyads 导入过早、DLL 搜索目录和核心库预载顺序不正确 | 第 7 节 |
| 旧预览在新参考行上仍可确认 | 草稿修订号未随参考行变化 | 第 8 节 |
| A 会话任务被登记到 B 会话 | 异步启动响应返回后重新读取了当前会话 | 第 8 节 |

## 3. 启动器重复启动与端口占用

### 3.1 现象

启动窗口显示：

```text
服务器已退出 (exit code 3)
```

`web_platform.log` 中出现：

```text
[Errno 10048] error while attempting to bind on address ('127.0.0.1', 8765)
通常每个套接字地址（协议/网络地址/端口）只允许使用一次。
```

### 3.2 根因

8765 端口上已有一个健康的平台实例。再次点击启动器会启动第二个实例，而不是复用现有实例。这是重复启动问题，不是 Python 包导入失败。

### 3.3 检查方法

```bash
curl http://127.0.0.1:8765/api/acquisition/status
```

健康且空闲的服务返回类似：

```json
{"state":"idle","recording":false,"last_run":null}
```

### 3.4 修复

当前 Windows 启动入口为项目根目录的 `start_web_platform.bat`。若默认端口已被占用，启动器调用采集配置接口核对启动器路径。同一项目的当前服务可直接复用。遇到其他程序或旧版服务会尝试后续端口，待新服务就绪后打开默认浏览器。启动窗口显示实际地址和服务日志。

## 4. 平台统一改名为 datacollection

### 4.1 迁移范围

本轮不是只改页面标题，而是完成后端整体迁移：

- `src/vlgp/` → `src/`；
- 所有 `from/import vlgp...` → `from/import datacollection...`；
- 项目包名和 CLI 入口改为 `datacollection`；
- 采集入口改为 `datacollection-acquire`；
- MVS、ADS 和 Job 环境变量统一使用 `DATACOLLECTION_*`；
- 默认 `repo_id`、`robot_type` 和前端内部命名同步迁移；
- 启动脚本、诊断脚本和测试同步更新。

当前启动命令：

```bash
python -m interfaces.web.app --host 127.0.0.1 --port 8765
```

### 4.2 注意事项

- 旧 `python -m vlgp...` 不再保留兼容别名，外部脚本必须同步更新；
- 不要只改目录名而遗漏子进程 `-m` 入口、测试中的 patch 路径或包元数据；
- 历史技术报告文件名不属于运行代码，可保留原名，避免破坏既有文档链接；
- 修改后必须重新启动后端，已运行的 Python 进程不会自动获得新模块代码。

## 5. 新旧对齐表同时存在时读取错误

### 5.1 现象

新版会话已经生成 `alignment/auto/grid.csv`，但读取图像时提示：

```text
synth_stereo/endoscope.right: no endoscope_right.filename column
```

### 5.2 根因

会话还保留旧版：

```text
camera_anchor_alignment/camera_anchor_alignment.csv
```

旧表使用下划线形式的列名，新表使用流 ID 派生的点号分隔列名。后端原先无条件优先旧表，导致新版 `capture_streams` 与旧表列结构不匹配。

### 5.3 修复

`infrastructure.persistence.session_detect.alignment_location()` 的读取顺序调整为：

1. 当前人工修订版本；
2. 自动对齐网格；
3. 可用的版本化网格；
4. 最后才回退旧版 CSV。

这样既保留旧会话读取能力，也避免旧文件遮蔽新版对齐结果。

## 6. MVS 腕部相机运行库问题

### 6.1 典型报错

```text
Could not load MVS SDK from ...\MvImport:
Could not find module 'MvCameraControl.dll' (or one of its dependencies).
```

两台腕部相机共用同一个 SDK，因此会同时失败。这一报错本身不能证明相机损坏、IP 错误或网络断开。

### 6.2 第一阶段：Runtime 未安装完整

最初检查发现：

- Python 绑定存在：`D:\ProgramFiles\MVS\Development\Samples\Python\MvImport`；
- MVS 主目录没有 `Runtime`；
- 安装目录中找不到 `MvCameraControl.dll`。

处理方式是使用厂商安装程序安装或修复完整 Runtime，不要从其他电脑随意复制单个 DLL。

### 6.3 第二阶段：Runtime 安装在公共组件目录

独立 Runtime 的实际位置为：

```text
C:\Program Files (x86)\Common Files\MVS\Runtime\Win64_x64\MvCameraControl.dll
```

32 位 Python 对应：

```text
C:\Program Files (x86)\Common Files\MVS\Runtime\Win32_i86\MvCameraControl.dll
```

即使文件已经存在，厂商 Python 绑定仍通过 `WinDLL("MvCameraControl.dll", winmode=0)` 按名称加载。仅调用 `os.add_dll_directory()` 在本机实测仍不足；**按完整路径预载 DLL 后再导入厂商绑定**可以正常加载。

### 6.4 项目修复

`mvs_capture.py` 现在自动尝试：

1. `DATACOLLECTION_MVS_RUNTIME` 指定的目录；
2. MVS 主安装目录下的 `Runtime/<架构>`；
3. `Common Files/MVS/Runtime/<架构>`。

找到 DLL 后按完整路径预载，并在进程内保留句柄。Python 绑定可用 `DATACOLLECTION_MVS_PYTHON` 或流级 `sdk_path` 指定。

### 6.5 验证命令

```bash
python -c "from infrastructure.acquisition.mvs.mvs_capture import list_devices; print(list_devices())"
```

本轮实际枚举到：

```text
169.254.25.1  MV-CS032-60GC
169.254.94.1  MV-CS032-60GC
```

四路自检中两台腕机均成功取得 1080×720 图像。若后续出现 MVS `0x80000203`，应优先检查 MVS Client 或另一进程是否独占相机。

## 7. TwinCAT ADS DLL 加载顺序问题

### 7.1 现象

```text
TwinCAT ADS 不可用...
Could not find module 'TcAdsDll.dll' (or one of its dependencies).
```

但实际文件存在：

```text
C:\TwinCAT\Common64\TcAdsDll.dll
C:\TwinCAT\Common64\AdsDll.dll
```

### 7.2 根因

问题由两个条件共同造成：

1. Python 3.8+ 的原生 DLL 解析不能继续简单依赖系统 `PATH`；
2. `import pyads` 会立即加载 `TcAdsDll.dll`，而旧代码在导入之后才尝试预载 `AdsDll.dll`，顺序过晚。

仅预载 `AdsDll.dll` 但未加入 Common64 搜索目录，本机实测仍会失败。

### 7.3 修复

`infrastructure.acquisition.twincat.ads_compat` 统一执行：

1. 确定与 Python 位数一致的 `Common64` 或 `Common32`；
2. 使用 `os.add_dll_directory()` 注册该目录；
3. 按完整路径预载 `AdsDll.dll`；
4. 保留搜索目录和 DLL 句柄；
5. 最后导入 `pyads`。

自定义目录可使用：

```text
DATACOLLECTION_ADS_DIR
```

该方案不修改系统 PATH，不复制或覆盖系统 DLL，也不修改 ADS 路由和 TwinCAT 服务。

### 7.4 验证

- 真实 `pyads 3.6.0` 加载成功；
- 实际连接 `169.254.226.99.1.1:851` 成功；
- 配置中的机器人关节符号读取成功；
- 缺少 DLL 或预载失败时，启动录制会返回 `503 ads_unavailable`，且不会调用采集进程。

## 8. 前端状态一致性与竞态

### 8.1 预览草稿失效

参考行切换、参考行手动输入或取消草稿时，必须递增 DraftGuard revision。否则旧参考行的异步预览可能在新参考行上启用“确认并重建”。

当前规则：只有仍属于当前草稿的预览才允许确认。

### 8.2 流水线会话归属

启动流水线时必须在第一次 `await` 前捕获会话 ID。迟到响应始终注册到原会话，只有页面仍停留在该会话时，才更新当前页面的 `pipelineJob` 和流水线状态。

### 8.3 其他已验证保护

- 会话加载和弹窗打开使用请求序号，丢弃迟到响应；
- 图像帧写入缓存前再次核对会话；
- 全局 JobStore 在弹窗关闭后继续轮询；
- 校正与标注完成后主页面统一刷新；
- 602 行会话时间轴右端 `0:20` 完整显示；
- 过期派生产物和采集自检指纹变化会触发门禁或失效。

## 9. 推荐复验顺序

### 9.1 静态与自动测试

在 SurgDataColl 环境中：

```bash
python tests/run_tests.py
node tools/probes/check_frontend_state.mjs
node tools/probes/check_ui_logic.mjs
```

当前结果：Python **107/107**，两套 Node 探针均 PASS。

### 9.2 启动与页面

1. 确认服务空闲；
2. 使用新 `datacollection` 入口启动；
3. 重复点击启动器，确认复用现有实例；
4. 刷新 Edge；
5. 打开真实会话，核对四路图像、曲线、当前行和末端时间标签。

### 9.3 硬件自检

1. MVS 枚举两台腕机；
2. 运行平台自检，确认双目和两路腕机均取帧成功；
3. 确认 ADS 能实际读取配置符号；
4. 核对磁盘预留和会话目录；
5. 再进行 10–20 秒四路短时联采；
6. 检查腕机画面、实际帧率、ExposureEnd 关联、丢帧和原始数据哈希。

## 10. 当前验收边界

- 本轮没有因排障而启动正式录制；
- 没有修改 PLC 符号、ADS 路由或系统 DLL；
- 没有复制、覆盖厂商 SDK 文件；
- 平台自检通过不代表腕机镜头盖、曝光、视野和图像内容已经验收；
- 长时写入稳定性、四路联采帧率和完整 LeRobot 数据质量仍需通过短时及长时实测确认。
