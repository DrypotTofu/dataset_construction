# 本地 Python 文件清单

路径按迁移前清点记录。旧 wheel 安装已迁到 var/tmp/wheel/legacy-install/。可移动的旧测试产物已迁到 var/tmp/tests/legacy/，受 Windows 文件占用的历史 Web 样本仍保留在原测试目录。实机脚本、SDK 副本和一次性诊断脚本作为现场证据保留。

| 路径 | 处置 |
| --- | --- |
| var/ads_diagnostics/pyads_ads.py | 保留，ADS 诊断证据或第三方依赖 |
| var/ads_diagnostics/pyads_ex.py | 保留，ADS 诊断证据或第三方依赖 |
| var/ads_diagnostics/pyads_init.py | 保留，ADS 诊断证据或第三方依赖 |
| var/ads_diagnostics/pydeps/ordlookup/__init__.py | 保留，ADS 诊断证据或第三方依赖 |
| var/ads_diagnostics/pydeps/ordlookup/oleaut32.py | 保留，ADS 诊断证据或第三方依赖 |
| var/ads_diagnostics/pydeps/ordlookup/ws2_32.py | 保留，ADS 诊断证据或第三方依赖 |
| var/ads_diagnostics/pydeps/ordlookup/wsock32.py | 保留，ADS 诊断证据或第三方依赖 |
| var/ads_diagnostics/pydeps/pefile.py | 保留，ADS 诊断证据或第三方依赖 |
| var/ads_diagnostics/pydeps/peutils.py | 保留，ADS 诊断证据或第三方依赖 |
| var/CameraParams_header.py | 保留，SDK 绑定参考副本 |
| var/diagnostics/knotting_11271522/analyze_quality.py | 保留，历史故障和会话诊断证据 |
| var/diagnostics/reproduce_job_status.py | 保留，历史故障和会话诊断证据 |
| var/hardware_validation/preflight.py | 保留，实机验收脚本待核对后再迁入 tools |
| var/hardware_validation/validate_session.py | 保留，实机验收脚本待核对后再迁入 tools |
| var/MvCameraControl_class.py | 保留，SDK 绑定参考副本 |
| var/suture_review/make_contact_sheets.py | 保留，现场评审脚本及产物 |
| var/suture_review/make_knot_sheets.py | 保留，现场评审脚本及产物 |
| var/suture_review/split_video.py | 保留，现场评审脚本及产物 |
| var/test_tmp/verify_alignment_preview_live.py | 删除候选，旧测试临时目录 |
| var/wheel_test/installed/datacollection/acquisition/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/ads_compat.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/base_source.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/camera_sdk.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/clock_fit.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/config.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/naming.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/process_workers/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/process_workers/action_scheduler.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/process_workers/frame_writer.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/process_workers/hws_camera_worker.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/process_workers/hws_capture.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/process_workers/live_preview.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/process_workers/mvs_action_camera_worker.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/process_workers/mvs_camera_worker.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/process_workers/mvs_capture.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/process_workers/worker_support.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/registry.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/session.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/session_layout.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/session_reader.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/sources/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/sources/camera_process.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/sources/hws_camera_process.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/sources/mvs_action_camera_process.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/sources/mvs_camera_process.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/sources/reserved_arm.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/sources/twincat.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/stop_signal.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/acquisition/timestamp.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/alignment/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/alignment/action_phase.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/alignment/adjuster.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/alignment/align_camera_anchor.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/alignment/archive/calibrate_temporal_drift.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/alignment/archive/unify_alignment.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/alignment/auto_table.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/alignment/camera_anchor.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/alignment/matching.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/alignment/revisions.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/alignment/trigger_phase.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/alignment/verify_alignment.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/analysis/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/analysis/analyze_gripper.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/analysis/analyze_session.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/analysis/archive/analyze_alignment.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/annotation_summary.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/annotations/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/annotations/catalog.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/annotations/instruments.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/annotations/repository.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/annotations/task_hierarchy.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/annotations/validation.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/annotations/vocabulary.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/calibration/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/calibration/collect_calibration.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/capture/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/capture/manual_acquisition.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/capture/preview_connected_cameras.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/capture/preview_single_camera.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/cli.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/config/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/config/profiles.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/constants.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/dataset/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/dataset/images_to_video.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/datasets/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/datasets/exporters/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/datasets/exporters/base.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/datasets/exporters/lerobot_v3.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/datasets/exporters/open_h.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/datasets/profiles.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/datasets/validation.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/domain/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/domain/adjustments.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/domain/annotations.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/domain/episode.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/domain/quality.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/domain/robot_signals.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/domain/session.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/domain/streams.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/domain/timeline.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/episodes/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/episodes/builder.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/episodes/ir.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/episodes/state_action.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/episodes/validator.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/infrastructure/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/infrastructure/atomic_io.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/infrastructure/process_tree.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/infrastructure/runtime_paths.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/infrastructure/version.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/kinematics/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/kinematics/fk.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/kinematics/transform.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/kinematics/validate.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/pipeline/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/pipeline/execution.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/pipeline/jobs.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/pipeline/lineage.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/pipeline/workbench.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/review/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/review/common.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/review/process_session.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/review/write_session_meta.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/acquisition_service.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/align_service.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/app.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/camera_service.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/frame_service.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/fs_browse.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/launcher.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/pipeline_service.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/routers/__init__.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/routers/alignment_v1.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/routers/annotations_v1.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/routers/workbench.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/session_admin.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/session_detect.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/session_index.py | 删除候选，旧 wheel 安装产物 |
| var/wheel_test/installed/datacollection/web/settings.py | 删除候选，旧 wheel 安装产物 |
