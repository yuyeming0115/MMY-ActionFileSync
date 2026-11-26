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
from utils.path_matcher import (
    find_same_name_folder,
    folder_names_match,
    normalize_path,
    suggest_target_folder,
)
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
        self.state = AppState()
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
        # 来源和目标不同名时，推测出的「正确目标文件夹」路径；点目标框里的修正链接就用它
        self._target_suggestion = ""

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
        self.transfer_panel.cancel_requested.connect(self.cancel_transfer)
        self.transfer_panel.clear_selection_requested.connect(self.action_diff_panel.clear_selection)
        self.preview_panel.path_dropped.connect(self._on_preview_path_dropped)
        self.preview_panel.direction_clicked.connect(self._on_compass_direction_clicked)
        self.source_target_bar.target_field.warning_link_clicked.connect(self._apply_target_suggestion)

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
            final_target = self._auto_match_target(source_path, target_path)

        # 用户手动更换目标时，记住其父目录作为目标根，供后续自动匹配递归兜底
        if target_changed and final_target and Path(final_target).parent.is_dir():
            self._save_target_root(normalize_path(str(Path(final_target).parent)))

        self.state.left_root_path = source_path
        self.state.right_root_path = final_target
        self.settings.setValue("paths/source", source_path)
        self.settings.setValue("paths/target", final_target)
        self.settings.sync()
        if self.source_target_bar.paths() != (source_path, final_target):
            self.source_target_bar.set_paths(source_path, final_target)
        # 每次路径变化后都检查一次：来源和目标不同名就在目标框右上角报警
        self._update_target_name_check()
        self.source_target_bar.refresh_button.setEnabled(bool(source_path and final_target))
        self._append_recent("source", source_path)
        self._append_recent("target", final_target)
        self._refresh_recent_menus()
        if source_path and final_target:
            self.refresh_compare()

    def _auto_match_target(self, source_path: str, current_target: str) -> str:
        """在目标侧寻找与来源末级目录同名的文件夹；找不到则保留原目标。"""
        name = Path(source_path).name
        if not name:
            return current_target
        roots: list[str] = []
        if current_target:
            roots.append(normalize_path(str(Path(current_target).parent)))
        remembered_root = self._target_root()
        if remembered_root and remembered_root not in roots:
            roots.append(remembered_root)
        # 当前目标本身也查一下：目标若是「装着所有角色的总目录」，同名角色文件夹就在它里面
        if current_target:
            current_root = normalize_path(current_target)
            if current_root not in roots:
                roots.append(current_root)
        matched = find_same_name_folder(name, *roots)
        if matched:
            normalized = normalize_path(matched)
            if normalized != current_target:
                self.transfer_panel.append_log(f"已自动匹配目标文件夹: {normalized}", "info")
            return normalized
        if roots:
            self.transfer_panel.append_log(
                f"目标目录下未找到同名文件夹“{name}”，已保留原目标。",
                "warning",
            )
        else:
            self.transfer_panel.append_log(
                "目标为空，无法自动匹配同名文件夹；请先手动选择一次目标目录。",
                "warning",
            )
        return current_target

    def _target_root(self) -> str:
        return str(self.settings.value("paths/target_root", "") or "")

    def _save_target_root(self, root: str) -> None:
        self.settings.setValue("paths/target_root", root)

    # ------------------------------------------------------------------
    # 目标目录防错：来源和目标文件夹名不一致时报警，并提供一键修正
    # ------------------------------------------------------------------
    def _target_name_mismatch(self) -> tuple[str, str] | None:
        """动作/图集模式下，来源和目标文件夹名不同时返回 (来源名, 目标名)；同名或无法比较时返回 None。"""
        if self.state.sync_options.mode == SYNC_MODE_UI:
            # UI 资源模式本来就是按文件名跨目录匹配，两边文件夹名不同很正常，不检查
            return None
        source = self.state.left_root_path or ""
        target = self.state.right_root_path or ""
        if folder_names_match(source, target):
            return None
        return Path(source).name, Path(target).name

    def _update_target_name_check(self) -> None:
        """不同名时在目标框右上角显示红色警告和修正链接；同名时清除警告。"""
        field = self.source_target_bar.target_field
        mismatch = self._target_name_mismatch()
        if mismatch is None:
            self._target_suggestion = ""
            field.set_warning("")
            return
        source_name, target_name = mismatch
        suggestion = suggest_target_folder(self.state.left_root_path, self.state.right_root_path)
        self._target_suggestion = suggestion
        if suggestion and Path(suggestion).is_dir():
            # 同名文件夹其实已经存在（比如手动选了总目录），点一下就切过去
            link_text = f"切换到「{source_name}」"
            detail = f"点击链接把目标切换到：\n{suggestion}"
        elif suggestion:
            # 同名文件夹还不存在：多半是新角色，点一下新建空文件夹并切过去
            link_text = f"新建「{source_name}」"
            detail = f"可能是新角色。点击链接会新建空文件夹并把目标切换过去：\n{suggestion}"
        else:
            link_text = ""
            detail = ""
        field.set_warning(
            f"与来源「{source_name}」不同名",
            link_text,
            tooltip=f"来源文件夹是「{source_name}」，目标文件夹是「{target_name}」，目标可能选错了。\n{detail}".strip(),
        )

    def _apply_target_suggestion(self) -> None:
        """点击目标框里的修正链接：同名文件夹不存在就先新建，再把目标切换过去。"""
        suggestion = self._target_suggestion
        if not suggestion or self._scan_in_progress or self._transfer_in_progress:
            return
        folder = Path(suggestion)
        if not folder.is_dir():
            try:
                # 只新建这一层空文件夹（parents=False：上一级必须已经存在，避免误建一长串目录）。
                # 在 SVN 里它属于「未加入版本控制」，不提交就不会影响别人。
                folder.mkdir(parents=False, exist_ok=True)
            except OSError as exc:
                self.transfer_panel.append_log(f"新建目标文件夹失败: {suggestion}（{exc}）", "error")
                QMessageBox.warning(self, "新建失败", f"无法新建目标文件夹：\n{suggestion}\n\n{exc}")
                return
            self.transfer_panel.append_log(f"已新建目标文件夹: {suggestion}", "info")
        source = self.state.left_root_path
        self.source_target_bar.set_paths(source, suggestion)
        self.on_paths_changed(source, suggestion)

    def _descend_to_same_name_folder(self, source_path: str, target_root: str) -> str:
        """在 target_root 里找和来源同名的文件夹；找到就返回它，找不到原样返回 target_root。"""
        if not source_path or self.state.sync_options.mode == SYNC_MODE_UI:
            return target_root
        if folder_names_match(source_path, target_root):
            # 已经同名，不用再往里找（否则可能误进更深处的同名文件夹）
            return target_root
        matched = find_same_name_folder(Path(source_path).name, target_root)
        if not matched:
            return target_root
        matched = normalize_path(matched)
        self.transfer_panel.append_log(f"已在常用目录中找到同名文件夹: {matched}", "info")
        return matched

    def _check_svn_local_changes(self) -> SvnCheckResult:
        """检查目标目录里有哪些文件在 SVN 有未提交的修改，并把结果写进日志。

        检查一般不到 1 秒；期间鼠标显示为等待状态，最多等 15 秒，超时就跳过。
        """
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            result = check_local_changes(self.state.right_root_path)
        finally:
            # 不管检查成功还是出错，都要把鼠标恢复正常
            QApplication.restoreOverrideCursor()
        if result.note:
            self.transfer_panel.append_log(result.note, "info")
        if result.changes:
            self.transfer_panel.append_log(
                f"SVN 检查：目标目录里有 {len(result.changes)} 个文件存在未提交的修改，请在确认窗口中留意。",
                "warning",
            )
        return result

    def _on_preview_path_dropped(self, role: str, path: str) -> None:
        """预览画布拖入目录：按 role 更新对应来源/目标目录并触发对比。"""
        source = path if role == "source" else (self.state.left_root_path or "")
        target = path if role == "target" else (self.state.right_root_path or "")
        self.source_target_bar.set_paths(source, target)
        self.on_paths_changed(source, target)

    def _append_recent(self, role: str, path: str) -> None:
        """把目录追加到对应角色的最近列表（去重、最多保留 10 条、最新在前）。"""
        if not path:
            return
        key = f"paths/recent_{role}"
        recent = self.settings.value(key, []) or []
        if isinstance(recent, str):
            recent = [recent]
        recent = [p for p in recent if p != path]
        recent.insert(0, path)
        self.settings.setValue(key, recent[:10])

    def _refresh_recent_menus(self) -> None:
        """从持久化读取最近目录列表并刷新来源/目标下拉菜单。"""
        self.source_target_bar.set_recent_paths(
            self.settings.value("paths/recent_source", []) or [],
            self.settings.value("paths/recent_target", []) or [],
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
        normalized = self._descend_to_same_name_folder(current_source, normalized)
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
        self.settings.setValue("paths/pinned_target_json", serialize_pinned_paths(self._pinned_targets))
        self.settings.sync()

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
        self._update_target_name_check()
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
        eligible = {
            file_item.relative_path
            for action in self.state.action_items
            for file_item in action.transferable_files
        }
        self.state.selected_file_paths.intersection_update(eligible)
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
        self.state.selected_file_paths = set(selected_paths)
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

    def _build_transfer_metadata(
        self,
    ) -> tuple[dict[str, str], dict[str, tuple[tuple[int, int], tuple[int, int]]]]:
        target_map: dict[str, str] = {}
        dimension_mismatches: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {}
        for action in self.state.action_items:
            for file_item in action.file_diffs:
                if file_item.resolved_target_relative_path != file_item.relative_path:
                    target_map[file_item.relative_path] = file_item.resolved_target_relative_path
                if (
                    file_item.has_dimension_mismatch
                    and file_item.source_dimensions is not None
                    and file_item.target_dimensions is not None
                ):
                    dimension_mismatches[file_item.relative_path] = (
                        file_item.source_dimensions,
                        file_item.target_dimensions,
                    )
        return target_map, dimension_mismatches

    def show_transfer_preview(self) -> None:
        paths = sorted(self.state.selected_file_paths)
        if not paths:
            QMessageBox.information(self, "提示", "请先勾选要传输的动作或文件。")
            return
        backup_enabled, backup_dir = self.source_target_bar.backup_config()
        is_ui_mode = self.state.sync_options.mode == SYNC_MODE_UI
        target_map, dimension_mismatches = self._build_transfer_metadata()
        # 覆盖前检查 SVN 本地修改（只读、不联网）；找不到 svn 命令时自动跳过，不影响传输
        svn_result = self._check_svn_local_changes()
        dialog = TransferPreviewDialog(
            self.state.left_root_path,
            self.state.right_root_path,
            paths,
            self.action_diff_service.file_to_action(self.state.action_items),
            backup_enabled=backup_enabled,
            backup_dir=backup_dir,
            action_statuses={action.relative_path: action.status for action in self.state.action_items},
            parent=self,
            target_map=target_map or None,
            dimension_mismatches=dimension_mismatches or None,
            expand_atlas=not is_ui_mode,
            ui_mode=is_ui_mode,
            # 来源和目标不同名时，确认窗口会显示红字并要求勾选「我已确认」
            name_mismatch=self._target_name_mismatch(),
            svn_changes=svn_result.changes,
            svn_note=svn_result.note,
        )
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
            selected = dialog.selected_paths() if accepted else []
        finally:
            dialog.deleteLater()
        if not accepted:
            return
        final_paths = selected
        if not final_paths:
            return
        self.action_diff_panel.set_selected_paths(set(final_paths))
        self._start_transfer(final_paths)

    def _start_transfer(self, relative_paths: list[str]) -> None:
        is_ui_mode = self.state.sync_options.mode == SYNC_MODE_UI
        target_map, _ = self._build_transfer_metadata()
        job = self.transfer_service.build_job_for_files(
            self.state.left_root_path,
            self.state.right_root_path,
            relative_paths,
            target_map=target_map or None,
            expand_atlas=not is_ui_mode,
        )
        if job.total_files == 0:
            QMessageBox.information(self, "提示", "选中范围内没有可复制文件。")
            return
        backup_enabled, backup_dir = self.source_target_bar.backup_config()
        if backup_enabled:
            try:
                backup_dir = BackupService.validate_backup_dir(
                    self.state.left_root_path,
                    self.state.right_root_path,
                    backup_dir,
                )
            except ValueError as exc:
                self.transfer_panel.append_log(f"传输前备份校验失败: {exc}", "error")
                QMessageBox.warning(self, "备份目录不可用", str(exc))
                return
        self.transfer_panel.reset_progress()
        self._backup_aborted = False
        self._backup_aborted_reason = ""
        self._transfer_in_progress = True
        self._transfer_cancel_token = CancellationToken()
        self.transfer_panel.set_busy(True)
        self.source_target_bar.set_busy(True)
        self.action_diff_panel.set_controls_enabled(False)
        self._success = 0
        self._failed = 0
        self._skipped = 0
        self.transfer_panel.append_log(f"开始传输，共 {job.total_files} 个文件。", "info")
        self._run_transfer_worker(
            TransferWorker(
                job,
                cancel_token=self._transfer_cancel_token,
                backup_enabled=backup_enabled,
                backup_dir=backup_dir,
                left_root=self.state.left_root_path,
                right_root=self.state.right_root_path,
            )
        )

    def cancel_transfer(self) -> None:
        """请求取消当前传输。"""
        if self._transfer_cancel_token:
            self._transfer_cancel_token.cancel()
            self.transfer_panel.append_log("正在取消传输…", "warning")

    def _run_transfer_worker(self, worker: TransferWorker) -> None:
        thread = QThread(self)
        worker.moveToThread(thread)
        worker.backup_started.connect(self._on_backup_started)
        worker.backup_progress.connect(self._on_backup_progress)
        worker.backup_finished.connect(self._on_backup_finished)
        worker.backup_skipped.connect(self._on_backup_skipped)
        worker.backup_failed.connect(self._on_backup_failed)
        worker.job_started.connect(self._on_job_started)
        worker.file_started.connect(self._on_file_started)
        worker.progress_changed.connect(self._on_progress_changed)
        worker.file_finished.connect(self._on_file_finished)
        worker.job_completed.connect(self._on_job_completed)
        worker.job_failed.connect(self._on_transfer_error)
        worker.job_completed.connect(thread.quit)
        thread.started.connect(worker.run)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(lambda: self._release_worker(worker, thread))
        self._active_threads.append(thread)
        self._active_workers.append(worker)
        thread.start()

    def _on_backup_started(self, total_files: int) -> None:
        self.transfer_panel.set_progress(0, total_files, prefix="备份进度")
        self.transfer_panel.status_label.setText(f"正在备份旧文件 (0/{total_files})")
        self.transfer_panel.append_log(
            f"开始传输前备份：共 {total_files} 个将被覆盖的目标旧文件。",
            "info",
        )

    def _on_backup_progress(self, current: int, total: int, relative_path: str) -> None:
        self.transfer_panel.set_progress(current, total, prefix="备份进度")
        self.transfer_panel.status_label.setText(f"正在备份旧文件: {relative_path} ({current}/{total})")

    def _on_backup_finished(self, created: bool, zip_path: str, file_count: int, total_bytes: int) -> None:
        if created:
            self.transfer_panel.append_log(
                f"传输前备份完成：{file_count} 个旧文件 ({self._format_size(total_bytes)}) -> {zip_path}",
                "success",
            )

    def _on_backup_skipped(self, reason: str) -> None:
        self.transfer_panel.append_log(f"传输前备份：{reason}", "info")

    def _on_backup_failed(self, message: str) -> None:
        self._backup_aborted = True
        self._backup_aborted_reason = message

    def _on_job_started(self, total_files: int) -> None:
        self._total_files = total_files
        self.transfer_panel.set_progress(0, total_files)

    def _on_file_started(self, index: int, relative_path: str, total_bytes: int) -> None:
        self.transfer_panel.set_file_started(relative_path)
        self.transfer_panel.append_log(
            f"[{index}/{self._total_files}] 开始复制: {relative_path} ({self._format_size(total_bytes)})",
            "info",
        )

    def _on_progress_changed(self, copied: int, total: int) -> None:
        # 只更新进度条，不改动 status_label（避免反复冲掉文件名/统计）
        if total:
            percent = copied * 100 // total
            self.transfer_panel.set_file_progress(percent)

    def _on_file_finished(self, index: int, relative_path: str, success: bool) -> None:
        if success:
            self._success += 1
        else:
            self._failed += 1
        self.transfer_panel.set_progress(index, self._total_files)
        self.transfer_panel.set_stats(self._success, self._failed, self._skipped)
        self.transfer_panel.append_log(
            f"[{index}/{self._total_files}] {'完成' if success else '失败'}: {relative_path}",
            "success" if success else "error",
        )

    def _on_transfer_error(self, message: str) -> None:
        self.transfer_panel.append_log(message, "error")

    def _on_job_completed(self, success: int, failed: int, skipped: int) -> None:
        self._transfer_in_progress = False
        self._transfer_cancel_token = None
        self.transfer_panel.set_stats(success, failed, skipped)
        if self._backup_aborted:
            reason = self._backup_aborted_reason or "未知错误"
            self._backup_aborted = False
            self._backup_aborted_reason = ""
            self.transfer_panel.set_busy(False)
            self.transfer_panel.set_transfer_enabled(True)
            self.source_target_bar.set_busy(False)
            self.action_diff_panel.set_controls_enabled(True)
            if not self._closing:
                QMessageBox.critical(
                    self,
                    "传输前备份失败",
                    f"备份失败，已中止本次传输（目标目录文件未被修改）：\n{reason}",
                )
            return
        was_cancelled = skipped > 0
        if was_cancelled:
            self.transfer_panel.append_log(
                f"传输已取消（成功 {success} · 失败 {failed} · 跳过 {skipped}）。",
                "warning",
            )
        else:
            self.transfer_panel.append_log(
                "传输完成，正在重新扫描。",
                "success" if failed == 0 else "warning",
            )
        self.transfer_panel.set_busy(False)
        self.source_target_bar.set_busy(False)
        self.action_diff_panel.set_controls_enabled(True)
        self.transfer_panel.set_transfer_enabled(True)
        # 取消或窗口关闭时不复扫，避免用户等待
        if not was_cancelled and not self._closing:
            QTimer.singleShot(0, self.refresh_compare)

    def clear_all_lists(self) -> None:
        if self._scan_in_progress or self._transfer_in_progress:
            return
        self._pending_refresh = False
        current_options = self.state.sync_options
        self.state = AppState(sync_options=current_options)
        self.source_target_bar.set_paths("", "")
        self.source_target_bar.set_scan_status("请选择来源和目标目录", "idle")
        self.source_target_bar.refresh_button.setEnabled(False)
        self.action_diff_panel.reset()
        self.preview_panel.clear_all()
        self.transfer_panel.reset_progress()
        self.transfer_panel.reset_actions()
        # 路径清空了，警告也一起清掉
        self._update_target_name_check()

    def _restore_recent_paths(self) -> None:
        source = normalize_path(str(self.settings.value("paths/source", "") or ""))
        target = normalize_path(str(self.settings.value("paths/target", "") or ""))
        self.state.left_root_path = source
        self.state.right_root_path = target
        self.source_target_bar.set_paths(source, target)
        self.source_target_bar.refresh_button.setEnabled(bool(source and target))
        self._refresh_recent_menus()
        self._pinned_targets = load_pinned_paths(self.settings.value("paths/pinned_target_json", None))
        self.source_target_bar.set_pinned_targets(self._pinned_targets)
        self._restore_backup_config()
        self._restore_sync_options()
        # 启动时恢复了上次的目录，也要检查一次是否同名
        self._update_target_name_check()
        if source and target:
            self.source_target_bar.set_scan_status("已恢复上次目录，点击“刷新对比”开始扫描", "idle")

    def _restore_sync_options(self) -> None:
        raw_mode = str(self.settings.value("sync/mode", SYNC_MODE_AUTO) or SYNC_MODE_AUTO)
        mode = raw_mode if raw_mode in {SYNC_MODE_AUTO, SYNC_MODE_UI} else SYNC_MODE_AUTO
        raw_strategy = str(self.settings.value("sync/uiMatchStrategy", UI_MATCH_RELATIVE) or UI_MATCH_RELATIVE)
        strategy = raw_strategy if raw_strategy in {UI_MATCH_RELATIVE, UI_MATCH_FILENAME} else UI_MATCH_RELATIVE
        overwrite_only = self._parse_bool_setting(
            self.settings.value("sync/uiOverwriteOnly", True),
            default=True,
        )
        include_non_images = self._parse_bool_setting(
            self.settings.value("sync/uiIncludeNonImages", False),
            default=False,
        )
        options = SyncOptions(
            mode=mode,
            ui_match_strategy=strategy,
            ui_overwrite_only=overwrite_only,
            ui_include_non_images=include_non_images,
        )
        self.state.sync_options = options
        self.source_target_bar.set_sync_options(options)
        is_ui = mode == SYNC_MODE_UI
        self.action_diff_panel.set_ui_mode(is_ui)
        self.preview_panel.set_ui_mode(is_ui)
        self.transfer_panel.set_ui_mode(is_ui)

    def _save_sync_options(self, options: SyncOptions) -> None:
        self.settings.setValue("sync/mode", options.mode)
        self.settings.setValue("sync/uiMatchStrategy", options.ui_match_strategy)
        self.settings.setValue("sync/uiOverwriteOnly", bool(options.ui_overwrite_only))
        self.settings.setValue("sync/uiIncludeNonImages", bool(options.ui_include_non_images))
        self.settings.sync()

    def _restore_backup_config(self) -> None:
        enabled = self._parse_bool_setting(
            self.settings.value("transfer/autoBackupEnabled", True),
            default=True,
        )
        if self.settings.contains("transfer/backupDir"):
            raw_dir = str(self.settings.value("transfer/backupDir", "") or "")
            backup_dir = normalize_path(raw_dir.strip()) if raw_dir.strip() else ""
        else:
            backup_dir = default_backup_dir()
        self.source_target_bar.set_backup_config(enabled, backup_dir)

    def _on_backup_config_changed(self, enabled: bool, backup_dir: str, *, sync_settings: bool = True) -> None:
        self.settings.setValue("transfer/autoBackupEnabled", bool(enabled))
        normalized = normalize_path(backup_dir.strip()) if backup_dir.strip() else ""
        self.settings.setValue("transfer/backupDir", normalized)
        if sync_settings:
            self.settings.sync()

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
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in {"true", "1", "yes"}:
            return True
        if text in {"false", "0", "no"}:
            return False
        return default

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
