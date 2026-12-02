"""扫描与预览协调器。

这个类负责目录扫描对比、同步模式切换、冲突目标指定、扫描结果与失败回调、
动作选中与朝向罗盘联动、左右预览后台加载，以及勾选摘要更新。
主控制器原文件过长，所以把这一组职责拆到这里。self._host 是主控制器宿主，
用于访问界面、服务和统一线程管理。host.state 会在清空界面时整体替换，
因此这里每次都现取 self._host.state，不提前缓存 state。扫描状态字段
（_scan_in_progress、_pending_refresh、_scan_cancel_token）留在主控制器，
因为关闭窗口、防重入判断和测试兼容性仍由主控制器统一维护。

这个类必须继承 QObject：ScanWorker 和 PreviewWorker 都运行在后台线程，
它们发出的信号只有连到住在主线程的 QObject 的 @Slot 方法上，Qt 才会把回调
自动切换回主线程执行；界面控件只能在主线程操作，否则会直接原生崩溃。
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QTimer, Slot
from PySide6.QtWidgets import QMessageBox

from models.preview_item import PreviewItem
from models.sync_options import SYNC_MODE_UI, SyncOptions
from utils.cancel_token import CancellationToken
from utils.path_matcher import normalize_path
from workers.preview_worker import PreviewWorker
from workers.scan_worker import ScanWorker

if TYPE_CHECKING:
    from controllers.main_controller import MainController


class ScanCoordinator(QObject):
    """负责扫描对比、结果汇总和左右预览加载的协调。"""

    def __init__(self, host: "MainController") -> None:
        # 把主控制器设为 parent，保证本协调器住在主线程并跟随窗口销毁
        super().__init__(host)
        self._host = host

    def refresh_compare(self) -> None:
        """发起一次左右目录扫描与对比；若正在扫描或传输则记下补跑请求。"""
        host = self._host
        if not host.state.left_root_path or not host.state.right_root_path:
            host.source_target_bar.set_scan_status("请选择来源和目标目录", "idle")
            return
        if host._scan_in_progress or host._transfer_in_progress:
            # 扫描/传输进行中：记下这次请求，等当前任务结束后自动补一次扫描，
            # 避免「点了刷新没反应」以及拖入新目录后仍显示旧结果。
            host._pending_refresh = True
            return
        host._pending_refresh = False
        host._scan_in_progress = True
        host._scan_cancel_token = CancellationToken()
        host.source_target_bar.set_scan_status("正在扫描并对比目录…", "busy")
        host.source_target_bar.set_busy(True)
        host.action_diff_panel.set_controls_enabled(False)
        host.transfer_panel.set_transfer_enabled(False)
        worker = ScanWorker(
            host.state.left_root_path,
            host.state.right_root_path,
            hash_cache=host._hash_cache,
            cancel_token=host._scan_cancel_token,
            sync_options=host.state.sync_options,
            target_overrides=host.state.ui_target_overrides,
        )
        host._run_worker(worker, self._on_compare_finished, self._on_worker_failed)

    def on_sync_options_changed(self, options: SyncOptions) -> None:
        """切换同步模式或 UI 资源选项后同步界面状态，并按需重新扫描或重算清单。"""
        host = self._host
        previous = host.state.sync_options
        host.state.sync_options = options
        host._save_sync_options(options)
        is_ui = options.mode == SYNC_MODE_UI
        host.action_diff_panel.set_ui_mode(is_ui)
        host.preview_panel.set_ui_mode(is_ui)
        host.transfer_panel.set_ui_mode(is_ui)
        # 切换模式后重新检查：UI 资源模式不检查文件夹名
        host.target_guard.update_warning()
        if previous.mode != options.mode or previous.ui_match_strategy != options.ui_match_strategy:
            host.state.ui_target_overrides.clear()

        only_overwrite_toggled = (
            previous.mode == options.mode == SYNC_MODE_UI
            and previous.ui_match_strategy == options.ui_match_strategy
            and previous.ui_include_non_images == options.ui_include_non_images
            and previous.ui_overwrite_only != options.ui_overwrite_only
        )
        if only_overwrite_toggled and host.state.compare_result is not None and not (
            host._scan_in_progress or host._transfer_in_progress
        ):
            # 仅切换「仅覆盖已有」不需要重新扫盘，直接基于现有比对结果重算清单即可
            self._on_compare_finished(host.state.compare_result)
            return
        if host.state.left_root_path and host.state.right_root_path:
            self.refresh_compare()

    def on_conflict_target_selected(self, source_rel: str, target_rel: str) -> None:
        """在 UI 资源模式下记录或清除用户手动指定的覆盖目标路径并刷新。"""
        host = self._host
        key = source_rel.casefold()
        if target_rel:
            host.state.ui_target_overrides[key] = target_rel
            host.transfer_panel.append_log(f"已手动指定覆盖目标: {source_rel} → {target_rel}", "info")
        else:
            host.state.ui_target_overrides.pop(key, None)
            host.transfer_panel.append_log(f"已取消手动指定目标: {source_rel}", "info")
        if host.state.left_root_path and host.state.right_root_path:
            self.refresh_compare()

    def cancel_scan(self) -> None:
        """请求取消当前扫描。"""
        host = self._host
        if host._scan_cancel_token:
            host._scan_cancel_token.cancel()
            host.source_target_bar.set_scan_status("正在取消…", "busy")

    @Slot(object)
    def _on_compare_finished(self, compare_result) -> None:
        """扫描线程完成后构建差异清单、刷新状态文案并触发待补跑扫描。"""
        host = self._host
        host._scan_in_progress = False
        host._scan_cancel_token = None
        host.state.compare_result = compare_result
        host.state.action_items = host.action_diff_service.build_actions(
            compare_result,
            sync_options=host.state.sync_options,
        )
        # 重新扫描后保留原来的勾选；动作清单会自动去掉这次已经不能传输的文件
        host.action_diff_panel.populate(host.state.action_items, host.state.selected_file_paths)
        action_count = len(host.state.action_items)
        update_count = sum(action.transfer_file_count > 0 for action in host.state.action_items)
        file_count = sum(action.transfer_file_count for action in host.state.action_items)
        is_ui_mode = host.state.sync_options.mode == SYNC_MODE_UI
        if not action_count:
            # 没有任何动作/资源可展示，清掉残留预览，避免误以为是当前目录的内容
            host.state.selected_relative_path = ""
            host.preview_panel.clear_all()
            if is_ui_mode:
                host.source_target_bar.set_scan_status("未扫描到 UI 资源文件", "error")
                host.transfer_panel.append_log(
                    "扫描完成，但目录中未发现匹配的 UI 资源文件（可检查「含非图片」选项）。",
                    "warning",
                )
            else:
                host.source_target_bar.set_scan_status("未识别到动作序列目录", "error")
                host.transfer_panel.append_log(
                    "扫描完成，但未在目录中识别到动作序列（请确认拖入的是资源目录而非其上级目录）。",
                    "warning",
                )
        elif self._is_same_directory():
            # 两侧同一目录：没有可传输文件，仅用于预览比对
            unit = "资源" if is_ui_mode else "动作"
            host.source_target_bar.set_scan_status(
                f"两侧为同一目录 · 仅预览 · 共 {action_count} 个{unit}",
                "ready",
            )
            host.transfer_panel.append_log(
                f"刷新完成：两侧为同一目录，仅用于预览对比，共 {action_count} 个{unit}。",
                "info",
            )
        elif is_ui_mode:
            conflict_count = sum(action.status == "conflict" for action in host.state.action_items)
            blocked_new_count = sum(
                action.status == "only_left" and bool(action.blocked_reasons)
                for action in host.state.action_items
            )
            status_text = f"扫描完成 · 共 {action_count} 个资源 · {update_count} 个待更新 · {file_count} 个文件"
            if conflict_count:
                status_text += f" · {conflict_count} 个冲突"
            host.source_target_bar.set_scan_status(status_text, "ready")
            log_parts = [f"刷新完成：共 {action_count} 个 UI 资源，{update_count} 个待更新，{file_count} 个文件"]
            if conflict_count:
                log_parts.append(f"{conflict_count} 个重名冲突（右键可手动指定目标）")
            if blocked_new_count:
                log_parts.append(f"{blocked_new_count} 个新增已拦截（仅覆盖模式）")
            host.transfer_panel.append_log(
                "，".join(log_parts) + "。",
                "success" if file_count else "info",
            )
        else:
            host.source_target_bar.set_scan_status(
                f"扫描完成 · 共 {action_count} 个动作 · {update_count} 个待更新 · {file_count} 个文件",
                "ready",
            )
            host.transfer_panel.append_log(
                f"刷新完成：共 {action_count} 个动作，{update_count} 个待更新，{file_count} 个文件。",
                "success" if file_count else "info",
            )
        host.source_target_bar.set_busy(False)
        host.action_diff_panel.set_controls_enabled(True)
        host.transfer_panel.set_transfer_enabled(True)
        self._run_pending_refresh()

    def _is_same_directory(self) -> bool:
        """来源与目标是否为同一个目录（仅预览场景）。"""
        host = self._host
        left = normalize_path(host.state.left_root_path or "")
        right = normalize_path(host.state.right_root_path or "")
        return bool(left) and left.casefold() == right.casefold()

    @Slot(str)
    def _on_worker_failed(self, message: str) -> None:
        """扫描被取消或失败时恢复界面状态并记录日志。"""
        host = self._host
        host._scan_in_progress = False
        host._scan_cancel_token = None
        host.source_target_bar.set_busy(False)
        host.action_diff_panel.set_controls_enabled(True)
        host.transfer_panel.set_transfer_enabled(True)
        if "取消" in message:
            host.source_target_bar.set_scan_status("扫描已取消", "idle")
            host.transfer_panel.append_log(message, "warning")
        else:
            host.source_target_bar.set_scan_status("扫描失败", "error")
            host.transfer_panel.append_log(message, "error")
            if not host._closing:
                QMessageBox.critical(host.window, "扫描失败", message)
        self._run_pending_refresh()

    def _run_pending_refresh(self) -> None:
        """当前任务结束后补跑一次被吞掉的刷新请求。"""
        host = self._host
        if host._closing or not host._pending_refresh:
            return
        host._pending_refresh = False
        QTimer.singleShot(0, host.refresh_compare)

    def on_action_selected(self, relative_path: str) -> None:
        """切换当前选中动作时清空旧预览、异步加载左右图并同步朝向罗盘。"""
        host = self._host
        host.state.selected_relative_path = relative_path
        host.preview_panel.clear_all()
        self.load_previews(relative_path)
        self._update_direction_context()

    def _on_compass_direction_clicked(self, direction: str) -> None:
        """预览区罗盘点击：跳转左侧清单到目标方向的同名动作，由清单联动刷新预览。"""
        host = self._host
        relative_path = host.state.selected_relative_path
        if not relative_path or host._scan_in_progress or host._transfer_in_progress:
            return
        action_name = relative_path.rstrip("/").split("/")[-1]
        if not host.action_diff_panel.jump_to_action(f"{direction}/{action_name}"):
            host.transfer_panel.append_log(f"清单中未找到 {direction}/{action_name}，无法跳转。", "warning")

    def _on_jump_filter_relaxed(self, relative_path: str) -> None:
        """自动放宽筛选以定位被隐藏的动作时提示用户。"""
        self._host.transfer_panel.append_log(f"{relative_path} 被当前过滤隐藏，已自动放宽过滤并定位。", "info")

    def _update_direction_context(self) -> None:
        """把当前动作的方向上下文同步给预览区方向罗盘。"""
        host = self._host
        if host.state.sync_options.mode == SYNC_MODE_UI:
            host.preview_panel.set_direction_context("", "", {}, set())
            return
        relative_path = host.state.selected_relative_path or ""
        action_name = relative_path.rstrip("/").split("/")[-1] if relative_path else ""
        parent = PurePosixPath(relative_path).parent.as_posix() if relative_path else "."
        direction = "" if parent == "." else parent
        direction_status = host.action_diff_panel.directions_for(action_name) if action_name else {}
        host.preview_panel.set_direction_context(
            direction,
            action_name,
            direction_status,
            host.action_diff_panel.all_directions(),
        )

    def on_selection_changed(self, selected_paths: set[str]) -> None:
        """勾选变化后重新汇总选中动作数、文件数与总字节数。"""
        host = self._host
        # 不用再复制一份：host.state.selection 和动作清单用的是同一个仓库，这里只更新底部摘要
        summary = host.action_diff_service.selected_summary(
            host.state.action_items,
            host.state.selected_file_paths,
        )
        host.transfer_panel.set_selection_summary(*summary)

    def load_previews(self, relative_path: str) -> None:
        """为指定相对路径同时启动左侧和右侧的后台预览加载。"""
        host = self._host
        if not host.state.compare_result:
            return
        pair = host.state.compare_result.node_map.get(relative_path.casefold())
        if not pair:
            return
        self._start_preview_worker("left", relative_path, pair.left)
        self._start_preview_worker("right", relative_path, pair.right)

    def _start_preview_worker(self, side: str, relative_path: str, node) -> None:
        """创建预览工作线程并挂入主控制器统一线程簿记。"""
        worker = PreviewWorker(side, relative_path, node)
        self._host._run_worker(worker, self._on_preview_finished, self._on_preview_failed)

    @Slot(object)
    def _on_preview_finished(self, item: PreviewItem) -> None:
        """预览加载完成后，仅在当前仍选中同一条目时更新对应画布。"""
        host = self._host
        if item.relative_path != host.state.selected_relative_path:
            return
        host.preview_panel.set_preview(item.side, item)

    @Slot(str, str)
    def _on_preview_failed(self, side: str, message: str) -> None:
        """预览加载失败时在对应画布显示错误状态并写日志。"""
        host = self._host
        item = PreviewItem(
            side=side,
            relative_path=host.state.selected_relative_path,
            source_path=None,
            cache_path=None,
            status="error",
            message=message,
        )
        host.preview_panel.set_preview(side, item)
        role = "来源" if side == "left" else "目标"
        host.transfer_panel.append_log(f"{role}预览失败: {message}", "error")
