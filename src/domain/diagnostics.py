"""Shared operator-facing diagnostics for the dataset workflow."""
from dataclasses import dataclass
from itertools import islice
from typing import Any, Iterable


@dataclass(frozen=True)
class DiagnosticSpec:
    code: str
    error_code: str | None
    category: str
    default_status: str
    title: str
    detail: str
    suggestion: str


_CATALOG_ROWS = (
    ('acq_source_failed', 'E-ACQ-001', 'acquisition', '数据源进程异常', '采集进程未能正常完成录制。', '检查设备连接和采集日志后重新录制。'),
    ('acq_stream_empty', 'E-ACQ-002', 'acquisition', '数据流无样本', '该流未写入任何样本。', '检查设备是否在线并确认已启用该数据流。'),
    ('acq_middle_gap_camera', 'E-ACQ-003', 'acquisition', '中段相机连续掉帧/断流', '录制中段出现连续的相机帧缺口。', '检查相机带宽和连接后重新录制。'),
    ('acq_middle_gap_robot', 'E-ACQ-004', 'acquisition', '中段机器人数据缺失', '录制中段缺少连续的机器人状态。', '检查机器人通信和采集日志后重新录制。'),
    ('acq_middle_missing_files', 'E-ACQ-005', 'acquisition', '中段图像文件缺失', '中段的帧索引指向缺失文件。', '检查写入日志，恢复文件或重新录制。'),
    ('acq_middle_coverage_gap', 'E-ACQ-006', 'acquisition', '中段起止覆盖不全', '有数据流未覆盖要求保留的完整时间范围。', '确认各设备启动与停止时间后重新录制。'),
    ('acq_short_session', 'W-ACQ-001', 'acquisition', '录制时长过短', '本次录制短于建议时长。', '确认任务是否录制完整，必要时重新录制。'),
    ('acq_invalid_timestamps', 'W-ACQ-002', 'acquisition', '存在无效或乱序时间戳', '采集时间戳缺失、无效或顺序异常。', '检查设备时钟及采集日志。'),
    ('acq_middle_single_drop', 'W-ACQ-003', 'acquisition', '中段相机单帧掉帧', '录制中段存在孤立的相机帧缺口。', '定位掉帧处，确认任务画面是否完整。'),
    ('outside_robot_coverage', 'E-ALN-001', 'alignment', '超出机器人时间范围', '参考网格样本不在机器人记录覆盖内。', '检查机器人记录边界并调整对齐偏移或保留区间。'),
    ('camera_out_of_range', 'E-ALN-002', 'alignment', '超出相机时间范围', '参考网格样本不在相机记录覆盖内。', '检查相机记录边界和偏移量。'),
    ('unpaired_camera_frame', 'E-ALN-003', 'alignment', '相机帧未配对', '参考网格上没有可用的相机匹配帧。', '检查相机时间戳及同步配对。'),
    ('match_gap_exceeded', 'E-ALN-004', 'alignment', '跨流时间误差超限', '数据流之间的匹配时差超过允许范围。', '检查设备同步并重新对齐。'),
    ('non_monotonic', 'E-ALN-005', 'alignment', '时间轴非递增', '存在重复或逆序的样本时间戳。', '检查原始时间戳与参考网格后重新构建。'),
    ('robot_coverage_low', 'E-ALN-006', 'alignment', '机器人有效覆盖率不足', '有效机器人状态未覆盖足够的参考网格。', '检查机器人记录范围和同步偏移。'),
    ('min_coverage_low', 'E-ALN-007', 'alignment', '整段有效率过低', '整段有效匹配比例低于对齐门槛。', '检查各流覆盖并重新调整对齐。'),
    ('coverage_drop_exceeded', 'E-ALN-008', 'alignment', '偏移后有效率降幅过大', '调整后的有效率较基准下降过多。', '对比调整前后的覆盖范围并重新选择偏移。'),
    ('clock_residual_high', 'W-ALN-001', 'alignment', '时钟拟合残差偏大', '时钟拟合的最大绝对残差超过阈值。', '检查设备时钟同步和拟合锚点。'),
    ('residual_drift_suspected', 'W-ALN-002', 'alignment', '首尾偏移差过大，疑似时钟漂移', '首尾所需偏移差过大，单次全局平移可能无法校正。', '复核首尾锚点并检查时钟漂移。'),
    ('near_match_limit', 'W-ALN-003', 'alignment', '相机匹配误差接近上限', '相机帧与参考时间的匹配余量较小。', '定位该帧并复核相机偏移与同步。'),
    ('video_ref_missing', 'E-VID-001', 'video', '缺少视频帧引用', '参考行缺少安全有效的图像路径。', '检查相机帧索引和对齐结果。'),
    ('video_file_missing', 'E-VID-002', 'video', '图像文件缺失', '帧引用指向不存在的图像文件。', '恢复缺失图像或排除受影响区间后重跑质检。'),
    ('video_decode_failed', 'E-VID-003', 'video', '图像解码失败', '图像无法读取或解码。', '检查文件是否损坏或可读，恢复后重跑质检。'),
    ('video_size_mismatch', 'E-VID-004', 'video', '图像分辨率不一致', '图像宽高与该流要求的分辨率不符。', '核对相机分辨率和导出配置。'),
    ('video_out_of_range', 'E-VID-005', 'video', '图像帧超出相机记录范围', '参考时间点不在该相机的有效范围内。', '检查相机偏移或缩短保留区间。'),
    ('video_match_gap', 'E-VID-006', 'video', '相机帧匹配误差超限或无效', '匹配时差不合法或未满足相机匹配规则。', '复核跨流同步并重新对齐。'),
    ('video_changed_during_check', 'E-VID-007', 'video', '质检期间图像文件发生变动', '同一文件在检查前后的指纹不同。', '等待所有写入结束后重新质检。'),
    ('episode_frame_reuse', 'E-VID-008', 'video', 'Episode 复用帧比例超限', '整段匹配中重复使用相机帧的比例过高。', '检查设备帧率和对齐结果，并人工复核画面。'),
    ('subtask_frame_reuse', 'E-VID-009', 'video', '子任务复用帧比例超限', '子任务内重复使用相机帧的比例过高。', '复核子任务画面和对齐，必要时调整标注区间。'),
    ('stereo_offset_mismatch', 'E-VID-010', 'video', '双目左右眼偏移量不一致', '双目相机的偏移差超过允许值。', '一致地调整左右眼时间偏移。'),
    ('dark_frame', 'W-VID-001', 'video', '画面过暗/黑屏', '图像平均亮度低于暗帧阈值。', '定位并检查光照、曝光与镜头遮挡。'),
    ('bright_frame', 'W-VID-002', 'video', '画面过曝/全白', '图像平均亮度高于过曝阈值。', '定位并检查曝光及反光。'),
    ('blur', 'W-VID-003', 'video', '画面明显模糊', '图像清晰度指标低于设定阈值。', '定位并检查对焦或运动模糊。'),
    ('non_finite', 'E-SIG-001', 'signal', '存在 NaN/Inf 非法数值', '状态或动作包含非有限值或超出导出数值范围。', '定位异常样本并检查原始机器人信号。'),
    ('array_shapes', 'E-SIG-002', 'signal', '状态或动作维度不匹配', '信号数组形状与样本规范不一致。', '检查机器人字段、动作窗口及导出配置。'),
    ('invalid_quaternion', 'E-SIG-003', 'signal', '姿态四元数未归一化', '姿态四元数的模长偏离一。', '检查原始姿态信号和转换配置。'),
    ('invalid_jaw', 'E-SIG-004', 'signal', '夹爪信号越界', '夹爪动作超出归一化范围。', '检查夹爪标定和归一化配置。'),
    ('frame_action_mismatch', 'E-SIG-005', 'signal', '帧与相邻机器人动作无法配对', '参考网格或连续动作窗口不满足配对要求。', '检查区间的连续性及动作窗口长度。'),
    ('invalid_samples_present', 'E-SIG-006', 'signal', '存在无效样本', '待检查的片段仍包含标为无效的样本。', '清洗异常区间并重新构建 Episode。'),
    ('episode_build_failed', 'E-SIG-007', 'signal', 'Episode 构建失败', '当前区间无法构建满足要求的 Episode。', '在视频清洗或标注中调整区间后重新质检。'),
    ('invalid_policy', 'E-SIG-008', 'signal', '无效值策略不支持 LeRobot 导出', '当前策略保留了带掩码的无效样本。', '改用拒绝或隔离策略并重新构建。'),
    ('low_motion', 'W-SIG-001', 'signal', '有效运动比例偏低', '检测到的有效运动占比低于阈值。', '检查静止片段是否应保留。'),
    ('fps_mismatch', 'W-SIG-002', 'signal', '实际帧率与目标帧率偏差较大', '样本间隔产生的实际帧率与目标不一致。', '复核参考网格、目标帧率和丢帧情况。'),
    ('partial_task', 'W-SIG-003', 'signal', '被截断的连续任务片段', '该片段只覆盖父任务的一部分。', '确认片段边界和标注是否符合导出目的。'),
    ('missing_frame_ref', 'W-SIG-004', 'signal', 'Episode 样本缺少相机帧引用', '部分 Episode 样本未关联所需相机帧。', '检查帧索引及对齐结果。'),
    ('language_mismatch', 'E-ANN-001', 'annotation', '指令文本或词表版本与锁定词表不符', '指令文本或词表版本与锁定词表不一致。', '重新选择锁定词表中的指令并保存标注。'),
    ('source_mismatch', 'E-ANN-002', 'annotation', 'Episode 溯源与当前对齐/标注/配置不一致', 'Episode 与当前对齐、标注或配置不一致。', '使用当前对齐与标注重新构建 Episode。'),
    ('empty_episode', 'E-EXP-001', 'export', '无可导出的有效样本或帧指纹', '没有可导出样本或缺失帧检查指纹。', '调整保留范围并重新质检。'),
    ('stale_report', 'E-EXP-002', 'export', '质量报告已过期', '质量报告的来源与当前输入不一致。', '使用当前输入重新运行质检。'),
    ('export_blocked_system', 'E-EXP-003', 'export', '存在不可豁免的系统错误', '仍有必须修复的检查失败项。', '根据具体诊断修复失败项后重跑质检。'),
)

DIAGNOSTIC_CATALOG: dict[str, DiagnosticSpec] = {
    code: DiagnosticSpec(code, number, category, 'fail' if number.startswith('E') else 'warn',
                         title, detail, suggestion)
    for code, number, category, title, detail, suggestion in _CATALOG_ROWS
}

for _code, _category, _title, _detail in (
    ('video_ok', 'video', '视频帧检查通过', '帧引用、解码、尺寸和时间匹配均已验证。'),
    ('signals_ok', 'signal', '机器人信号检查通过', '状态、动作和样本时间均已验证。'),
    ('frame_action', 'signal', '帧与动作配对通过', '每帧均配对到相邻状态导出的动作。'),
    ('language', 'annotation', '指令检查通过', '指令与锁定词表一致。'),
    ('source', 'annotation', 'Episode 溯源检查通过', '对齐、标注和配置均与当前输入一致。'),
    ('stereo_offset_ok', 'video', '双目偏移检查通过', '左右眼偏移差在允许范围内。'),
):
    DIAGNOSTIC_CATALOG[_code] = DiagnosticSpec(_code, None, _category, 'pass', _title, _detail, '')


def lookup_diagnostic(code: str) -> DiagnosticSpec | None:
    return DIAGNOSTIC_CATALOG.get(code)


def make_diagnostic(code: str, *, status: str | None = None, category: str | None = None,
                    title: str | None = None, message: str | None = None,
                    detail: str | None = None, suggestion: str | None = None,
                    stream: str | None = None, start_ns: int | str | None = None,
                    end_ns: int | str | None = None, count: int = 1,
                    samples: Iterable[dict[str, Any]] | None = None,
                    actual: Any = None, threshold: Any = None,
                    actual_text: str | None = None, threshold_text: str | None = None) -> dict[str, Any]:
    spec = lookup_diagnostic(code)
    status = status or (spec.default_status if spec else 'warn')
    if status not in ('pass', 'warn', 'fail'):
        raise ValueError(f'Unknown diagnostic status: {status!r}')
    detail = detail if detail is not None else (spec.detail if spec else '检查发现异常。')
    entry = {'code': code, 'error_code': spec.error_code if spec and status != 'pass' else None,
             'category': category or (spec.category if spec else 'quality'), 'status': status,
             'title': title or (spec.title if spec else '质量检查异常'),
             'message': message if message is not None else detail, 'detail': detail, 'count': count}
    if status != 'pass':
        entry['suggestion'] = suggestion or (spec.suggestion if spec else '复核受影响区间和技术详情。')
    entry.update({key: value for key, value in (
        ('stream', stream), ('start_ns', str(start_ns) if start_ns is not None else None),
        ('end_ns', str(end_ns) if end_ns is not None else None), ('actual', actual),
        ('threshold', threshold), ('actual_text', actual_text), ('threshold_text', threshold_text),
    ) if value is not None})
    if samples is not None:
        entry['samples'] = [{'start_ns': str(sample['start_ns']),
                             'end_ns': str(sample.get('end_ns', sample['start_ns'])),
                             'label': str(sample.get('label', f'定位 #{index}'))}
                            for index, sample in enumerate(islice(samples, 5), 1)]
    return entry
