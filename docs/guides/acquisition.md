# SDK 采集与时间戳

生产入口提供两份四路配置：`config/acquisition/default.yaml`（四路均为 1280×720、30 FPS）和 `config/acquisition/examples/endoscope_1080p30.yaml`（双目为 1920×1080、30 FPS，两路腕机为 1280×720、30 FPS）。`config/acquisition/examples/endoscope_only_1080p30.yaml` 的视频仅采集双目内窥镜，两路均为 1920×1080、30 FPS，不包含腕机，但包含 TwinCAT 机器人状态。HWS 用设备名称标识左右目，MVS 用相机 IP 标识 Arm1 和 Arm3。两个内窥镜视频流共享 `stereo_group: endoscope`，可以联动校正，腕机独立。每个流的采集进程把 `metadata.csv` 写入会话目录，worker 日志集中在 `log/acquisition/workers/`。启动就绪要求该路图像和对应元数据已经写出。同名会话的目录无法重新打开用于录制。

```text
session/
  session.json
  endoscope.left/metadata.csv
  endoscope.right/metadata.csv
  wrist.arm_1/metadata.csv
  wrist.arm_1/clock_sync.csv
  wrist.arm_3/metadata.csv
  wrist.arm_3/clock_sync.csv
  robot_pose/robot_pose_arm<N>/twincat_poses.csv
```

## 时间戳语义

- **HWS HDPro1、HDPro2**。SDK 回调给出 `device_timestamp_100ns` 和 `device_frame_index`。采集卡接收内窥镜输出的视频信号，SDK 帧时间记为 `hws_capture_frame`。回调一进入就另存主机到达时间。离线计算使用设备时钟和低延迟回调样本拟合主机时间。换算仍包含内窥镜视频链路与采集卡的固定延迟。独立测量每路曝光结束到采集卡的时间差后，可分别填写 `capture_delay_ns`，对齐时扣除；原始帧时间和来源保留。
- **MVS 腕机**。两份生产配置均对两路腕机请求 1280×720、30 FPS，写入 MVS `Width`、`Height` 和 `AcquisitionFrameRate` 节点；实际尺寸以逐帧元数据为准，实际帧率由设备时间戳核验。默认 `timestamp_policy: exposure_end`，保存相机实际发出的结束事件时间。事件带 `BlockId` 时按帧号关联。当前两台腕机的固件把 `BlockId` 填为零，程序先用图像设备时间找到对应的 `ExposureStart`，再用相机报告的曝光时长和帧周期约束曝光窗口，确认区间内唯一的 `ExposureEnd`。关联方式、曝光开始时间、配置或逐帧曝光时长、图像设备时间和主机收到事件、帧的时间随帧保存。无法唯一配对的图像会丢弃并记入日志，连续五秒无法配对会终止采集。无帧号时需固定曝光或可读取的逐帧曝光时长；显式 `device_frame` 模式供设备诊断。
- **对齐**。默认使用同一个主机 GigE Action 命令触发两台腕机。MVS 通过设备时钟 latch 将曝光起止映射到主机，再映射到 PLC。有双路软触发记录时，腕机按曝光开始配对，取两路曝光起止四个时刻的平均值作为网格参考。缺少软触发记录的会话使用每帧的曝光中点配对，取两个中点的平均值作为网格参考。内窥镜左右目按主机到帧时间配对并取均值。各臂选择最近的原始状态，内窥镜帧对按时间顺序一对一匹配到腕机帧对。人工偏移统一应用到两路内窥镜的到帧时间。网格 CSV 保存曝光起止、中点、各组参考时间和机器人源记录。
- **处理默认值**。2026-11-21 的 20 秒四路联采中，两路腕机均实测约 59.98 FPS，但抽帧均为全黑，仅证明采集链路达到目标，不能作为有效画面验收；长时稳定性和腕机成像仍需复核。生产配置采用 30 Hz 参考网格，最近帧匹配上限为 18 ms，60 步动作块保留 2 秒跨度。采集帧率与对齐网格解耦，设备时间戳保持原有语义，历史会话按各自元数据保留原网格。可在审核时裁出连续有效区间，或用 Episode 的 `quarantine` 策略按有效区间拆分。

## SDK 与现场检查

- HWS 运行库默认使用 `D:/ProgramFiles/HWS_Capture_SDK_v6.0.0/binX64/hwscapture.dll`。可设置 `HWS_SDK_DLL`，或在流中填写 `sdk_dll`。
- 同一进程中使用同一 HWS DLL 的采集实例共享 SDK 生命周期。回调会丢弃尺寸、首平面指针或 BGRA 行跨度无效的帧，并在第 1、10 次及每 100 次丢帧时记录警告。
- MVS 从安装目录的 `Development/Samples/Python/MvImport` 加载厂商绑定。自定义安装路径请设置 `DATACOLLECTION_MVS_PYTHON` 或流的 `sdk_path`。程序会自动预载安装目录或 `Common Files/MVS/Runtime` 下与 Python 位数一致的 `MvCameraControl.dll`；自定义运行库目录可设置 `DATACOLLECTION_MVS_RUNTIME`。腕机需可由 SDK 独占打开。若返回 `0x80000203`，先在 MVS Client 或相机当前控制端释放控制，再运行预览和自检。
- 生产配置使用腕机原有的 GigE 包间隔。单机试验缩短包间隔可达到约 34 fps，但四路联采时出现较多曝光事件丢失。可选的 `packet_delay_ticks` 只供有专门链路测试结果的配置使用，正常停止时恢复相机原值。
- TwinCAT 需要 `pyads`、Beckhoff ADS 运行库、PLC 路由和配置中的符号。HWS、MVS 和 ADS 仅在调用相应硬件功能时加载。
- SDK 取帧成功和曝光时间分别验收。HWS 验证左右目持续写帧和设备时间单调。MVS 核对两台腕机逐帧保存的 `ExposureEnd` 与关联依据。四路与 PLC 同录时核对丢帧、磁盘吞吐、时钟残差和匹配覆盖率。


## 定时停止与数据收尾

定时采集和终端中断先通知主线程数据源停止。采集循环退出后，会话才排空写入队列、关闭写入器并写入会话清单。每个会话实例只用于一次录制，重试使用新会话名。相机适配器在重试未通过就绪握手的启动时，会将同一实例产生的失败目录移入会话内的 .failed_camera_starts，保留原始文件供排查。手动采集日志中的 elapsed 是录制阶段耗时，停止结果由 status 标明。ISO 时间字符串使用毫秒精度，整数纳秒字段仍是原始时间基准。

## 采后完整度审查

手动、定时和 Web 录制停止并落盘后，自动审查录制时间轴中间 95%（首尾各去 2.5%）。录制起止以设备就绪和开始停止为准；没有这些标记的历史会话使用各流首尾时间戳的中位数。相机间隔达到配置周期的 1.8 倍报单帧告警，达到 2.8 倍报连续缺帧错误；机器人间隔超过实际中位周期的 5 倍与 50 ms 中的较大值，或核心数值为空或非有限时报错。审查还检查流的起止覆盖、空流及缺失或零字节图像，不解码图像。

跨越审查窗口边界的采样间隔只计算窗口内的部分。

审查结果写入 `session.json` 的 `capture_audit` 字段。失败时退出码为 `2`，原始数据保留；Web 的录制窗和工作台显示诊断，会话列表标出采审异常。对历史会话可用 `datacollection session audit --session <dir>` 补查；添加 `--no-write` 只查看，添加 `--json` 输出结构化结果。

## 导出时的输入约定

Episode 的 quarantine 模式在原始对齐网格上切分连续有效区间并重建动作窗口。导出阶段若仍发现无效样本，需用 quarantine 策略从网格重建 Episode。Open-H JSONL 中 observations.images 的值是相对于各流根目录的帧路径。根目录列在同一条记录的 provenance.frame_roots 中，帧文件留在源会话内。移动数据时需要同步调整读取方的根目录。
