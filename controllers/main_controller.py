from __future__ import annotations

import time
from pathlib import Path, PurePosixPath

from PySide6.QtCore import QThread, QTimer, QUrl, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

from models.app_state import AppState
from models.preview_item import PreviewItem
from models.sync_options import (
    SYNC_MODE_AUTO,
    SYNC_MODE_UI,
    SyncOptions,
    UI_MATCH_FILENAME,
    UI_MATCH_RELATIVE,
)
from services.action_diff_service import ActionDiffService
from services.backup_service import BackupService, default_backup_dir
from services.transfer_service import TransferService
from utils.cancel_token import CancellationToken
from utils.hash_utils import HashCache
from utils.svn_status import SvnCheckResult, check_local_changes
from utils.app_settings import parse_bool
from controllers.target_guard import TargetGuard
from controllers.transfer_coordinator import TransferCoordinator
from utils.path_matcher import normalize_path
from utils.pinned_paths import (
    add_pinned_path,
    contains_pinned_path,
    load_pinned_paths,
    move_pinned_path,
    remove_pinned_path,
    serialize_pinned_paths,
)
from views.main_window import MainWindow
from views.redundancy_dialog import RedundancyDialog
from views.transfer_preview_dialog import TransferPreviewDialog
from workers.preview_worker import PreviewWorker
from workers.scan_worker import ScanWorker
from workers.transfer_worker import TransferWorker


class MainController(MainWindow):
    def __init__(self) -> None:
        super().__init__()
        # 勾选状态只存一份：AppState 直接用动作清单里的那个仓库
        self.state = AppState(selection=self.action_diff_panel.selection)
        self._hash_cache = HashCache()
        self.action_diff_service = ActionDiffService(hash_cache=self._hash_cache)
        self.transfer_service = TransferService()
        self._active_threads: list[QThread] = []
        self._active_workers: list[object] = []
        self._total_files = 0
        self._success = 0
        self._failed = 0
        self._skipped = 0
        self._scan_in_progress = False
        self._transfer_in_progress = False
        self._pending_refresh = False
        self._scan_cancel_token: CancellationToken | None = None
        self._transfer_cancel_token: CancellationToken | None = None
        self._pinned_targets: list[str] = []
        self._backup_aborted = False
        self._backup_aborted_reason = ""
        self._closing = False
        # 目标目录防错（自动匹配同名文件夹、不同名报警、一键修正），代码在 controllers/target_guard.py
        self.target_guard = TargetGuard(self)
        # 传输协调器独立管理确认窗口、SVN 检查和传输回调，宿主仍负责线程簿记。
        self.transfer_coordinator = TransferCoordinator(self)

        self.source_target_bar.path_changed.connect(self.on_paths_changed)
        self.source_target_bar.refresh_requested.connect(self.refresh_compare)
        self.source_target_bar.cancel_requested.connect(self.cancel_scan)
        self.source_target_bar.clear_requested.connect(self.clear_all_lists)
        self.source_target_bar.redundancy_scan_requested.connect(self.open_redundancy_scan)
        self.source_target_bar.pinned_target_selected.connect(self.switch_to_pinned_target)
        self.source_target_bar.pin_current_target_requested.connect(self.toggle_pin_current_target)
        self.source_target_bar.add_pinned_target_requested.connect(self.add_pinned_target)
        self.source_target_bar.unpin_target_requested.connect(self.unpin_target_path)
        self.source_target_bar.move_pinned_target_requested.connect(self.move_pinned_target)
        self.source_target_bar.backup_config_changed.connect(
            lambda enabled, path: self._on_backup_config_changed(enabled, path, sync_settings=True)
        )
        self.source_target_bar.backup_config_edited.connect(
            lambda enabled, path: self._on_backup_config_changed(enabled, path, sync_settings=False)
        )
        self.source_target_bar.open_backup_dir_requested.connect(self._open_backup_dir)
        self.source_target_bar.reset_backup_dir_requested.connect(self._reset_backup_dir)
        self.source_target_bar.sync_options_changed.connect(self.on_sync_options_changed)
        self.action_diff_panel.action_selected.connect(self.on_action_selected)
        self.action_diff_panel.selection_changed.connect(self.on_selection_changed)
        self.action_diff_panel.jump_filter_relaxed.connect(self._on_jump_filter_relaxed)
        self.action_diff_panel.conflict_target_selected.connect(self.on_conflict_target_selected)
        self.transfer_panel.transfer_requested.connect(self.show_transfer_preview)
        self.transfer_panel.cancel_requested.connect(self.transfer_coordinator.cancel_transfer)
        self.transfer_panel.clear_selection_requested.connect(self.action_diff_panel.clear_selection)
        self.preview_panel.path_dropped.connect(self._on_preview_path_dropped)
        self.preview_panel.direction_clicked.connect(self._on_compass_direction_clicked)
        self.source_target_bar.target_field.warning_link_clicked.connect(self.target_guard.apply_suggestion)

        self._restore_recent_paths()

    def closeEvent(self, event) -> None:  # type: ignore[override]
        if self._active_threads:
            reply = QMessageBox.question(
                self,
                "任务进行中",
                "当前有正在运行的扫描或传输任务，是否取消并退出？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                event.ignore()
                return
            self._closing = True
            self._pending_refresh = False
            # 请求取消所有任务
            if self._scan_cancel_token:
                self._scan_cancel_token.cancel()
            if self._transfer_cancel_token:
                self._transfer_cancel_token.cancel()
            # 等待后台线程安全退出，防止关闭窗口时强杀或破坏正在清理的临时文件
            deadline = time.monotonic() + 5.0
            while any(not self._thread_finished(thread) for thread in list(self._active_threads)) and time.monotonic() < deadline:
                QApplication.processEvents()
                time.sleep(0.01)
            for thread in list(self._active_threads):
                try:
                    if thread.isRunning():
                        thread.quit()
                        thread.wait(500)
                except RuntimeError:
                    pass
            QApplication.processEvents()
            if any(not self._thread_finished(thread) for thread in list(self._active_threads)):
                self._closing = False
                event.ignore()
                QMessageBox.warning(self, "等待任务结束", "后台任务仍在收尾清理，请稍候几秒后再关闭窗口。")
                return
            super().closeEvent(event)
            return
        self._closing = True
        self._pending_refresh = False
        super().closeEvent(event)

    def on_paths_changed(self, source_path: str, target_path: str) -> None:
        # 入口统一归一化，保证拖放/对话框/设置恢复等来源的路径可正确比较
        source_path = normalize_path(source_path)
        target_path = normalize_path(target_path)
        source_changed = source_path != self.state.left_root_path
        target_changed = target_path != self.state.right_root_path
        final_target = target_path

        if source_changed or target_changed:
            self.state.ui_target_overrides.clear()

        # 来源变化（拖入/选择）时，自动在目标侧寻找同名文件夹并填入（仅动作/图集模式）
        if (
            source_changed
            and not target_changed
            and source_path
            and self.state.sync_options.mode != SYNC_MODE_UI
        ):
            final_target = self.target_guard.auto_match(source_path, target_path)

        # 用户手动更换目标时，记住其父目录作为目标根，供后续自动匹配递归兜底
        if target_changed:
            self.target_guard.remember_target_root(final_target)

        self.state.left_root_path = source_path
        self.state.right_root_path = final_target
        self.settings.save_last_paths(source_path, final_target)
        if self.source_target_bar.paths() != (source_path, final_target):
            self.source_target_bar.set_paths(source_path, final_target)
        # 每次路径变化后都检查一次：来源和目标不同名就在目标框右上角报警
        self.target_guard.update_warning()
        self.source_target_bar.refresh_button.setEnabled(bool(source_path and final_target))
        self._append_recent("source", source_path)
        self._append_recent("target", final_target)
        self._refresh_recent_menus()
        if source_path and final_target:
            self.refresh_compare()

    def _target_root(self) -> str:
        """记住的目标根目录（旧名字保留，测试里会用到）。"""
        return self.settings.target_root()

    def _on_preview_path_dropped(self, role: str, path: str) -> None:
        """预览画布拖入目录：按 role 更新对应来源/目标目录并触发对比。"""
        source = path if role == "source" else (self.state.left_root_path or "")
        target = path if role == "target" else (self.state.right_root_path or "")
        self.source_target_bar.set_paths(source, target)
        self.on_paths_changed(source, target)

    def _append_recent(self, role: str, path: str) -> None:
        """把目录追加到对应角色的最近列表（去重、最多保留 10 条、最新在前）。"""
        self.settings.add_recent_path(role, path)

    def _refresh_recent_menus(self) -> None:
        """从持久化读取最近目录列表并刷新来源/目标下拉菜单。"""
        self.source_target_bar.set_recent_paths(
            self.settings.recent_paths("source"),
            self.settings.recent_paths("target"),
        )

    def switch_to_pinned_target(self, path: str) -> None:
        """一键切换右侧目标目录到已固定的常用目录。"""
        if self._scan_in_progress or self._transfer_in_progress:
            return
        normalized = normalize_path(path.strip())
        if not normalized:
            return
        if not Path(normalized).is_dir():
            self.transfer_panel.append_log(f"右侧常用目录不存在: {normalized}", "warning")
            reply = QMessageBox.question(
                self,
                "常用目录不存在",
                f"右侧常用目录不存在或暂不可访问：\n{normalized}\n\n是否将其从右侧常用目录中取消固定？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply == QMessageBox.Yes:
                self.unpin_target_path(normalized)
            else:
                self.source_target_bar.sync_pinned_state()
            return
        current_source = self.state.left_root_path or ""
        current_target = self.state.right_root_path or ""
        # 常用目录通常是「装着很多角色的总目录」：里面有和来源同名的文件夹就直接进去
        normalized = self.target_guard.descend_to_same_name(current_source, normalized)
        if current_target and normalize_path(current_target).casefold() == normalized.casefold():
            self.source_target_bar.sync_pinned_state()
            if current_source and self.state.compare_result is None:
                self.refresh_compare()
            return
        self.source_target_bar.set_paths(current_source, normalized)
        self.transfer_panel.append_log(f"已切换右侧目标目录: {normalized}", "info")
        self.on_paths_changed(current_source, normalized)
        if not current_source:
            self.source_target_bar.set_scan_status("已切换右侧目录，请选择来源目录", "idle")

    def toggle_pin_current_target(self) -> None:
        """钉住或取消固定当前右侧目录。"""
        current = normalize_path(self.source_target_bar.target_field.path().strip())
        if not current:
            return
        if contains_pinned_path(self._pinned_targets, current):
            self.unpin_target_path(current)
        else:
            self.pin_target_path(current)

    def add_pinned_target(self) -> None:
        """通过目录选择器添加并固定右侧常用目录。"""
        path = QFileDialog.getExistingDirectory(
            self,
            "选择要固定的右侧常用目录",
            self.state.right_root_path or "",
        )
        if path:
            self.pin_target_path(path)

    def pin_target_path(self, path: str) -> None:
        """固定指定路径到右侧常用目录。"""
        normalized = normalize_path(path.strip())
        if not normalized:
            return
        updated, changed = add_pinned_path(self._pinned_targets, normalized)
        if not changed:
            self.source_target_bar.sync_pinned_state()
            self.transfer_panel.append_log(f"该目录已在右侧常用目录中: {normalized}", "info")
            return
        self._pinned_targets = updated
        self._save_pinned_targets()
        self.source_target_bar.set_pinned_targets(self._pinned_targets)
        self.transfer_panel.append_log(f"已固定右侧常用目录: {normalized}", "info")

    def unpin_target_path(self, path: str) -> None:
        """取消固定指定右侧常用目录。"""
        normalized = normalize_path(path.strip())
        updated, changed = remove_pinned_path(self._pinned_targets, normalized)
        if not changed:
            return
        self._pinned_targets = updated
        self._save_pinned_targets()
        self.source_target_bar.set_pinned_targets(self._pinned_targets)
        self.transfer_panel.append_log(f"已取消固定右侧常用目录: {normalized}", "info")

    def move_pinned_target(self, path: str, delta: int) -> None:
        """左右调整右侧常用目录的排序位置。"""
        updated, changed = move_pinned_path(self._pinned_targets, path, delta)
        if not changed:
            return
        self._pinned_targets = updated
        self._save_pinned_targets()
        self.source_target_bar.set_pinned_targets(self._pinned_targets)

    def _save_pinned_targets(self) -> None:
        self.settings.save_pinned_targets(self._pinned_targets)

    def open_redundancy_scan(self) -> None:
        """打开冗余帧扫描工具；若在工具里移动了来源目录下的文件，回来后刷新对比。"""
        dialog = RedundancyDialog(default_root=self.state.left_root_path or "", parent=self)
        dialog.exec()
        scanned_root = normalize_path(dialog.scanned_root())
        if dialog.moved_anything and scanned_root and scanned_root == normalize_path(self.state.left_root_path):
            self.refresh_compare()

    def refresh_compare(self) -> None:
        if not self.state.left_root_path or not self.state.right_root_path:
            self.source_target_bar.set_scan_status("请选择来源和目标目录", "idle")
            return
        if self._scan_in_progress or self._transfer_in_progress:
            # 扫描/传输进行中：记下这次请求，等当前任务结束后自动补一次扫描，
            # 避免「点了刷新没反应」以及拖入新目录后仍显示旧结果。
            self._pending_refresh = True
            return
        self._pending_refresh = False
        self._scan_in_progress = True
        self._scan_cancel_token = CancellationToken()
        self.source_target_bar.set_scan_status("正在扫描并对比目录…", "busy")
        self.source_target_bar.set_busy(True)
        self.action_diff_panel.set_controls_enabled(False)
        self.transfer_panel.set_transfer_enabled(False)
        worker = ScanWorker(
            self.state.left_root_path,
            self.state.right_root_path,
            hash_cache=self._hash_cache,
            cancel_token=self._scan_cancel_token,
            sync_options=self.state.sync_options,
            target_overrides=self.state.ui_target_overrides,
        )
        self._run_worker(worker, self._on_compare_finished, self._on_worker_failed)

    def on_sync_options_changed(self, options: SyncOptions) -> None:
        previous = self.state.sync_options
        self.state.sync_options = options
        self._save_sync_options(options)
        is_ui = options.mode == SYNC_MODE_UI
        self.action_diff_panel.set_ui_mode(is_ui)
        self.preview_panel.set_ui_mode(is_ui)
        self.transfer_panel.set_ui_mode(is_ui)
        # 切换模式后重新检查：UI 资源模式不检查文件夹名
        self.target_guard.update_warning()
        if previous.mode != options.mode or previous.ui_match_strategy != options.ui_match_strategy:
            self.state.ui_target_overrides.clear()

        only_overwrite_toggled = (
            previous.mode == options.mode == SYNC_MODE_UI
            and previous.ui_match_strategy == options.ui_match_strategy
            and previous.ui_include_non_images == options.ui_include_non_images
            and previous.ui_overwrite_only != options.ui_overwrite_only
        )
        if only_overwrite_toggled and self.state.compare_result is not None and not (
            self._scan_in_progress or self._transfer_in_progress
        ):
            self._on_compare_finished(self.state.compare_result)
            return
        if self.state.left_root_path and self.state.right_root_path:
            self.refresh_compare()

    def on_conflict_target_selected(self, source_rel: str, target_rel: str) -> None:
        key = source_rel.casefold()
        if target_rel:
            self.state.ui_target_overrides[key] = target_rel
            self.transfer_panel.append_log(f"已手动指定覆盖目标: {source_rel} → {target_rel}", "info")
        else:
            self.state.ui_target_overrides.pop(key, None)
            self.transfer_panel.append_log(f"已取消手动指定目标: {source_rel}", "info")
        if self.state.left_root_path and self.state.right_root_path:
            self.refresh_compare()

    def cancel_scan(self) -> None:
        """请求取消当前扫描。"""
        if self._scan_cancel_token:
            self._scan_cancel_token.cancel()
            self.source_target_bar.set_scan_status("正在取消…", "busy")

    def _on_compare_finished(self, compare_result) -> None:
        self._scan_in_progress = False
        self._scan_cancel_token = None
        self.state.compare_result = compare_result
        self.state.action_items = self.action_diff_service.build_actions(
            compare_result,
            sync_options=self.state.sync_options,
        )
        # 重新扫描后保留原来的勾选；动作清单会自动去掉这次已经不能传输的文件
        self.action_diff_panel.populate(self.state.action_items, self.state.selected_file_paths)
        action_count = len(self.state.action_items)
        update_count = sum(action.transfer_file_count > 0 for action in self.state.action_items)
        file_count = sum(action.transfer_file_count for action in self.state.action_items)
        is_ui_mode = self.state.sync_options.mode == SYNC_MODE_UI
        if not action_count:
            # 没有任何动作/资源可展示，清掉残留预览，避免误以为是当前目录的内容
            self.state.selected_relative_path = ""
            self.preview_panel.clear_all()
            if is_ui_mode:
                self.source_target_bar.set_scan_status("未扫描到 UI 资源文件", "error")
                self.transfer_panel.append_log(
                    "扫描完成，但目录中未发现匹配的 UI 资源文件（可检查「含非图片」选项）。",
                    "warning",
                )
            else:
                self.source_target_bar.set_scan_status("未识别到动作序列目录", "error")
                self.transfer_panel.append_log(
                    "扫描完成，但未在目录中识别到动作序列（请确认拖入的是资源目录而非其上级目录）。",
                    "warning",
                )
        elif self._is_same_directory():
            # 两侧同一目录：没有可传输文件，仅用于预览比对
            unit = "资源" if is_ui_mode else "动作"
            self.source_target_bar.set_scan_status(
                f"两侧为同一目录 · 仅预览 · 共 {action_count} 个{unit}",
                "ready",
            )
            self.transfer_panel.append_log(
                f"刷新完成：两侧为同一目录，仅用于预览对比，共 {action_count} 个{unit}。",
                "info",
            )
        elif is_ui_mode:
            conflict_count = sum(action.status == "conflict" for action in self.state.action_items)
            blocked_new_count = sum(
                action.status == "only_left" and bool(action.blocked_reasons)
                for action in self.state.action_items
            )
            status_text = f"扫描完成 · 共 {action_count} 个资源 · {update_count} 个待更新 · {file_count} 个文件"
            if conflict_count:
                status_text += f" · {conflict_count} 个冲突"
            self.source_target_bar.set_scan_status(status_text, "ready")
            log_parts = [f"刷新完成：共 {action_count} 个 UI 资源，{update_count} 个待更新，{file_count} 个文件"]
            if conflict_count:
                log_parts.append(f"{conflict_count} 个重名冲突（右键可手动指定目标）")
            if blocked_new_count:
                log_parts.append(f"{blocked_new_count} 个新增已拦截（仅覆盖模式）")
            self.transfer_panel.append_log(
                "，".join(log_parts) + "。",
                "success" if file_count else "info",
            )
        else:
            self.source_target_bar.set_scan_status(
                f"扫描完成 · 共 {action_count} 个动作 · {update_count} 个待更新 · {file_count} 个文件",
                "ready",
            )
            self.transfer_panel.append_log(
                f"刷新完成：共 {action_count} 个动作，{update_count} 个待更新，{file_count} 个文件。",
                "success" if file_count else "info",
            )
        self.source_target_bar.set_busy(False)
        self.action_diff_panel.set_controls_enabled(True)
        self.transfer_panel.set_transfer_enabled(True)
        self._run_pending_refresh()

    def _is_same_directory(self) -> bool:
        """来源与目标是否为同一个目录（仅预览场景）。"""
        left = normalize_path(self.state.left_root_path or "")
        right = normalize_path(self.state.right_root_path or "")
        return bool(left) and left.casefold() == right.casefold()

    def _on_worker_failed(self, message: str) -> None:
        self._scan_in_progress = False
        self._scan_cancel_token = None
        self.source_target_bar.set_busy(False)
        self.action_diff_panel.set_controls_enabled(True)
        self.transfer_panel.set_transfer_enabled(True)
        if "取消" in message:
            self.source_target_bar.set_scan_status("扫描已取消", "idle")
            self.transfer_panel.append_log(message, "warning")
        else:
            self.source_target_bar.set_scan_status("扫描失败", "error")
            self.transfer_panel.append_log(message, "error")
            if not self._closing:
                QMessageBox.critical(self, "扫描失败", message)
        self._run_pending_refresh()

    def _run_pending_refresh(self) -> None:
        """当前任务结束后补跑一次被吞掉的刷新请求。"""
        if self._closing or not self._pending_refresh:
            return
        self._pending_refresh = False
        QTimer.singleShot(0, self.refresh_compare)

    def on_action_selected(self, relative_path: str) -> None:
        self.state.selected_relative_path = relative_path
        self.preview_panel.clear_all()
        self.load_previews(relative_path)
        self._update_direction_context()

    def _on_compass_direction_clicked(self, direction: str) -> None:
        """预览区罗盘点击：跳转左侧清单到目标方向的同名动作，由清单联动刷新预览。"""
        relative_path = self.state.selected_relative_path
        if not relative_path or self._scan_in_progress or self._transfer_in_progress:
            return
        action_name = relative_path.rstrip("/").split("/")[-1]
        if not self.action_diff_panel.jump_to_action(f"{direction}/{action_name}"):
            self.transfer_panel.append_log(f"清单中未找到 {direction}/{action_name}，无法跳转。", "warning")

    def _on_jump_filter_relaxed(self, relative_path: str) -> None:
        self.transfer_panel.append_log(f"{relative_path} 被当前过滤隐藏，已自动放宽过滤并定位。", "info")

    def _update_direction_context(self) -> None:
        """把当前动作的方向上下文同步给预览区方向罗盘。"""
        if self.state.sync_options.mode == SYNC_MODE_UI:
            self.preview_panel.set_direction_context("", "", {}, set())
            return
        relative_path = self.state.selected_relative_path or ""
        action_name = relative_path.rstrip("/").split("/")[-1] if relative_path else ""
        parent = PurePosixPath(relative_path).parent.as_posix() if relative_path else "."
        direction = "" if parent == "." else parent
        direction_status = self.action_diff_panel.directions_for(action_name) if action_name else {}
        self.preview_panel.set_direction_context(
            direction,
            action_name,
            direction_status,
            self.action_diff_panel.all_directions(),
        )

    def on_selection_changed(self, selected_paths: set[str]) -> None:
        # 不用再复制一份：self.state.selection 和动作清单用的是同一个仓库，这里只更新底部摘要
        summary = self.action_diff_service.selected_summary(
            self.state.action_items,
            self.state.selected_file_paths,
        )
        self.transfer_panel.set_selection_summary(*summary)

    def load_previews(self, relative_path: str) -> None:
        if not self.state.compare_result:
            return
        pair = self.state.compare_result.node_map.get(relative_path.casefold())
        if not pair:
            return
        self._start_preview_worker("left", relative_path, pair.left)
        self._start_preview_worker("right", relative_path, pair.right)

    def _start_preview_worker(self, side: str, relative_path: str, node) -> None:
        worker = PreviewWorker(side, relative_path, node)
        self._run_worker(worker, self._on_preview_finished, self._on_preview_failed)

    def _on_preview_finished(self, item: PreviewItem) -> None:
        if item.relative_path != self.state.selected_relative_path:
            return
        self.preview_panel.set_preview(item.side, item)

    def _on_preview_failed(self, side: str, message: str) -> None:
        item = PreviewItem(
            side=side,
            relative_path=self.state.selected_relative_path,
            source_path=None,
            cache_path=None,
            status="error",
            message=message,
        )
        self.preview_panel.set_preview(side, item)
        role = "来源" if side == "left" else "目标"
        self.transfer_panel.append_log(f"{role}预览失败: {message}", "error")

    def _build_transfer_metadata(self):
        return self.transfer_coordinator._build_transfer_metadata()

    def show_transfer_preview(self):
        return self.transfer_coordinator.show_transfer_preview()

    def _start_transfer(self, relative_paths):
        return self.transfer_coordinator._start_transfer(relative_paths)

    def cancel_transfer(self) -> None:
        """保留旧的控制器入口，实际取消动作交给传输协调器。"""
        self.transfer_coordinator.cancel_transfer()

    def clear_all_lists(self) -> None:
        if self._scan_in_progress or self._transfer_in_progress:
            return
        self._pending_refresh = False
        current_options = self.state.sync_options
        # 清空界面时换一个新的 AppState，但勾选仓库还是同一个（下面 reset() 会把它清空）
        self.state = AppState(sync_options=current_options, selection=self.action_diff_panel.selection)
        self.source_target_bar.set_paths("", "")
        self.source_target_bar.set_scan_status("请选择来源和目标目录", "idle")
        self.source_target_bar.refresh_button.setEnabled(False)
        self.action_diff_panel.reset()
        self.preview_panel.clear_all()
        self.transfer_panel.reset_progress()
        self.transfer_panel.reset_actions()
        # 路径清空了，警告也一起清掉
        self.target_guard.update_warning()

    def _restore_recent_paths(self) -> None:
        source, target = self.settings.last_paths()
        self.state.left_root_path = source
        self.state.right_root_path = target
        self.source_target_bar.set_paths(source, target)
        self.source_target_bar.refresh_button.setEnabled(bool(source and target))
        self._refresh_recent_menus()
        self._pinned_targets = self.settings.pinned_targets()
        self.source_target_bar.set_pinned_targets(self._pinned_targets)
        self._restore_backup_config()
        self._restore_sync_options()
        # 启动时恢复了上次的目录，也要检查一次是否同名
        self.target_guard.update_warning()
        if source and target:
            self.source_target_bar.set_scan_status("已恢复上次目录，点击“刷新对比”开始扫描", "idle")

    def _restore_sync_options(self) -> None:
        # 读取和「值不认识就用默认值」的检查都在 AppSettings.sync_options() 里
        options = self.settings.sync_options()
        self.state.sync_options = options
        self.source_target_bar.set_sync_options(options)
        is_ui = options.mode == SYNC_MODE_UI
        self.action_diff_panel.set_ui_mode(is_ui)
        self.preview_panel.set_ui_mode(is_ui)
        self.transfer_panel.set_ui_mode(is_ui)

    def _save_sync_options(self, options: SyncOptions) -> None:
        self.settings.save_sync_options(options)

    def _restore_backup_config(self) -> None:
        # 从没设置过备份目录时，用当前系统的默认备份目录
        enabled, backup_dir = self.settings.backup_config(default_dir=default_backup_dir())
        self.source_target_bar.set_backup_config(enabled, backup_dir)

    def _on_backup_config_changed(self, enabled: bool, backup_dir: str, *, sync_settings: bool = True) -> None:
        # sync_settings=False：用户正在输入框里打字，先记在内存里，打完再写盘
        self.settings.save_backup_config(enabled, backup_dir, sync=sync_settings)

    def _open_backup_dir(self, path: str) -> None:
        target = (path or "").strip() or self.source_target_bar.backup_config()[1]
        if not target:
            QMessageBox.information(self, "提示", "请先设置备份目录。")
            return
        folder = Path(target)
        if folder.is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
            return
        reply = QMessageBox.question(
            self,
            "备份目录尚未创建",
            f"备份目录当前不存在（首次执行有覆盖的传输时会自动创建）：\n{target}\n\n是否现在创建并打开？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply == QMessageBox.Yes:
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                QMessageBox.warning(self, "创建备份目录失败", f"无法创建备份目录：\n{target}\n\n{exc}")
                return
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _reset_backup_dir(self) -> None:
        default_dir = default_backup_dir()
        enabled, _ = self.source_target_bar.backup_config()
        self.source_target_bar.set_backup_config(enabled, default_dir)
        self._on_backup_config_changed(enabled, default_dir)
        self.transfer_panel.append_log(f"已恢复默认备份目录: {default_dir}", "info")

    @staticmethod
    def _parse_bool_setting(value: object, default: bool = True) -> bool:
        # 实际的判断逻辑已移到 utils/app_settings.py 的 parse_bool，这里保留旧名字方便旧代码调用
        return parse_bool(value, default)

    def _run_transfer_thread(self, worker) -> None:
        # 传输协调器复用这里的统一线程簿记，避免它直接管理主控制器线程列表。
        thread = QThread(self)
        worker.moveToThread(thread)
        worker.job_completed.connect(thread.quit)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(lambda: self._release_worker(worker, thread))
        thread.started.connect(worker.run)
        self._active_threads.append(thread)
        self._active_workers.append(worker)
        thread.start()

    def _run_worker(self, worker, finished, failed) -> None:
        thread = QThread(self)
        worker.moveToThread(thread)
        worker.finished.connect(finished)
        worker.failed.connect(failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(lambda: self._release_worker(worker, thread))
        thread.started.connect(worker.run)
        self._active_threads.append(thread)
        self._active_workers.append(worker)
        thread.start()

    def _release_worker(self, worker: object, thread: QThread) -> None:
        if worker in self._active_workers:
            self._active_workers.remove(worker)
        if thread in self._active_threads:
            self._active_threads.remove(thread)

    @staticmethod
    def _thread_finished(thread: QThread) -> bool:
        try:
            return not thread.isRunning()
        except RuntimeError:
            return True

    @staticmethod
    def _format_size(size: int) -> str:
        if size >= 1024 ** 2:
            return f"{size / 1024 ** 2:.1f} MB"
        if size >= 1024:
            return f"{size / 1024:.1f} KB"
        return f"{size} B"
