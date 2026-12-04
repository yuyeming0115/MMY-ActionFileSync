from __future__ import annotations

import time

from PySide6.QtCore import QObject, QThread
# 保留 QDesktopServices / QFileDialog 导出：既有测试会通过 controllers.main_controller.* 打桩它们的方法
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from models.app_state import AppState
from models.sync_options import SYNC_MODE_UI, SyncOptions
from services.action_diff_service import ActionDiffService
from services.transfer_service import TransferService
from utils.cancel_token import CancellationToken
from utils.hash_utils import HashCache
from utils.app_settings import parse_bool
from controllers.backup_settings import BackupSettings
from controllers.path_presets import PathPresets
from controllers.scan_coordinator import ScanCoordinator
from controllers.target_guard import TargetGuard
from controllers.transfer_coordinator import TransferCoordinator
from utils.path_matcher import normalize_path
from utils.transfer_history import TransferHistoryStore
from utils.workspace_presets import WorkspacePreset
from views.first_run_setup_dialog import FirstRunSetupDialog
from views.main_window import MainWindow
from views.redundancy_dialog import RedundancyDialog
from views.transfer_history_dialog import TransferHistoryDialog


class MainController(QObject):
    """主控制器：通过组合持有 MainWindow，不再直接继承窗口控件。"""

    def __init__(
        self,
        window: MainWindow | None = None,
        history_store: TransferHistoryStore | None = None,
    ) -> None:
        # 保留 QObject 基类，让工作线程和 Scan/Transfer 协调器仍归属主线程事件循环
        super().__init__()
        self.window = window if window is not None else MainWindow()
        self.window.set_close_guard(self._handle_window_close)
        self.history_store = (
            history_store
            if history_store is not None
            else TransferHistoryStore(self.settings.history_file_path())
        )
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
        self._workspace_presets: list[WorkspacePreset] = []
        self._backup_aborted = False
        self._backup_aborted_reason = ""
        self._closing = False
        # 目标目录防错（自动匹配同名文件夹、不同名报警、一键修正），代码在 controllers/target_guard.py
        self.target_guard = TargetGuard(self)
        # 传输协调器独立管理确认窗口、SVN 检查和传输回调，宿主仍负责线程簿记。
        self.transfer_coordinator = TransferCoordinator(self)
        # 扫描协调器负责目录扫描对比、模式切换与预览加载，宿主仍负责线程簿记。
        self.scan_coordinator = ScanCoordinator(self)
        # 常用/最近目录与备份设置管理，分别拆到 controllers/path_presets.py 和 backup_settings.py
        self.path_presets = PathPresets(self)
        self.backup_settings = BackupSettings(self)

        self.source_target_bar.path_changed.connect(self.on_paths_changed)
        self.source_target_bar.refresh_requested.connect(self.refresh_compare)
        self.source_target_bar.cancel_requested.connect(self.scan_coordinator.cancel_scan)
        self.source_target_bar.clear_requested.connect(self.clear_all_lists)
        self.source_target_bar.redundancy_scan_requested.connect(self.open_redundancy_scan)
        self.source_target_bar.transfer_history_requested.connect(self.open_transfer_history)
        self.source_target_bar.default_paths_setup_requested.connect(self.open_default_paths_setup)
        self.source_target_bar.pinned_target_selected.connect(self.switch_to_pinned_target)
        self.source_target_bar.pin_current_target_requested.connect(self.path_presets.toggle_pin_current_target)
        self.source_target_bar.add_pinned_target_requested.connect(self.path_presets.add_pinned_target)
        self.source_target_bar.unpin_target_requested.connect(self.unpin_target_path)
        self.source_target_bar.move_pinned_target_requested.connect(self.move_pinned_target)
        self.source_target_bar.backup_config_changed.connect(
            lambda enabled, path: self.backup_settings.on_changed(enabled, path, sync_settings=True)
        )
        self.source_target_bar.backup_config_edited.connect(
            lambda enabled, path: self.backup_settings.on_changed(enabled, path, sync_settings=False)
        )
        self.source_target_bar.open_backup_dir_requested.connect(self.backup_settings.open_dir)
        self.source_target_bar.reset_backup_dir_requested.connect(self.backup_settings.reset_dir)
        self.source_target_bar.sync_options_changed.connect(self.scan_coordinator.on_sync_options_changed)
        self.source_target_bar.workspace_preset_selected.connect(self.path_presets.apply_workspace_preset)
        self.source_target_bar.save_workspace_preset_requested.connect(self.path_presets.prompt_save_workspace_preset)
        self.source_target_bar.delete_workspace_preset_requested.connect(self.path_presets.delete_workspace_preset)
        self.action_diff_panel.action_selected.connect(self.scan_coordinator.on_action_selected)
        self.action_diff_panel.selection_changed.connect(self.scan_coordinator.on_selection_changed)
        self.action_diff_panel.jump_filter_relaxed.connect(self.scan_coordinator._on_jump_filter_relaxed)
        self.action_diff_panel.conflict_target_selected.connect(self.on_conflict_target_selected)
        self.transfer_panel.transfer_requested.connect(self.show_transfer_preview)
        self.transfer_panel.cancel_requested.connect(self.transfer_coordinator.cancel_transfer)
        self.transfer_panel.clear_selection_requested.connect(self.action_diff_panel.clear_selection)
        self.transfer_panel.backup_settings_requested.connect(self.backup_settings.open_settings_dialog)
        self.transfer_panel.svn_commit_requested.connect(self.transfer_coordinator.open_svn_commit)
        self.preview_panel.path_dropped.connect(self.path_presets._on_preview_path_dropped)
        self.preview_panel.direction_clicked.connect(self.scan_coordinator._on_compass_direction_clicked)
        self.source_target_bar.target_field.warning_link_clicked.connect(self.target_guard.apply_suggestion)

        self.path_presets.restore_initial_state()

    @property
    def settings(self):
        """转发主窗口设置对象，兼容既有调用。"""
        return self.window.settings

    @property
    def source_target_bar(self):
        """转发顶部路径栏控件，兼容既有调用与测试。"""
        return self.window.source_target_bar

    @property
    def action_diff_panel(self):
        """转发左侧动作清单面板，兼容既有调用与测试。"""
        return self.window.action_diff_panel

    @property
    def preview_panel(self):
        """转发右侧预览面板，兼容既有调用与测试。"""
        return self.window.preview_panel

    @property
    def transfer_panel(self):
        """转发底部传输状态面板，兼容既有调用与测试。"""
        return self.window.transfer_panel

    @property
    def action_container(self):
        """转发左侧分栏容器，兼容既有一致性检查测试。"""
        return self.window.action_container

    @property
    def preview_container(self):
        """转发右侧分栏容器，兼容既有一致性检查测试。"""
        return self.window.preview_container

    @property
    def main_splitter(self):
        """转发左右分栏器，兼容既有一致性检查测试。"""
        return self.window.main_splitter

    def show(self) -> None:
        """转发显示主窗口，兼容直接调用 controller.show() 的既有测试。"""
        self.window.show()

    def resize(self, *args, **kwargs) -> None:
        """转发调整主窗口大小，兼容既有测试。"""
        self.window.resize(*args, **kwargs)

    def minimumSize(self):
        """转发主窗口最小尺寸，兼容既有测试。"""
        return self.window.minimumSize()

    def minimumWidth(self) -> int:
        """转发主窗口最小宽度，兼容既有测试。"""
        return self.window.minimumWidth()

    def close(self) -> bool:
        """转发关闭主窗口，触发 MainWindow.closeEvent 与关闭守卫。"""
        return self.window.close()

    def findChildren(self, *args, **kwargs):
        """在主窗口的控件树里查找子控件，兼容既有 UI 巡检测试。"""
        return self.window.findChildren(*args, **kwargs)

    def deleteLater(self) -> None:
        """释放控制器时一并延迟销毁组合进来的主窗口。"""
        try:
            self.window.deleteLater()
        except RuntimeError:
            pass
        super().deleteLater()

    def _handle_window_close(self) -> bool:
        """拦截窗口关闭请求：若仍有后台线程在跑，先询问用户并等待安全收尾。"""
        if self._active_threads:
            reply = QMessageBox.question(
                self.window,
                "任务进行中",
                "当前有正在运行的扫描或传输任务，是否取消并退出？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return False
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
                QMessageBox.warning(
                    self.window,
                    "等待任务结束",
                    "后台任务仍在收尾清理，请稍候几秒后再关闭窗口。",
                )
                return False
            return True
        self._closing = True
        self._pending_refresh = False
        return True

    def on_paths_changed(self, source_path: str, target_path: str) -> None:
        """保留旧的控制器入口，实际路径变化处理交给常用/最近目录模块。"""
        self.path_presets.on_paths_changed(source_path, target_path)

    def _target_root(self) -> str:
        """记住的目标根目录（旧名字保留，测试里会用到）。"""
        return self.settings.target_root()

    def switch_to_pinned_target(self, path: str) -> None:
        """保留旧的控制器入口，实际常用目录切换交给常用/最近目录模块。"""
        self.path_presets.switch_to_pinned_target(path)

    def pin_target_path(self, path: str) -> None:
        """保留旧的控制器入口，实际固定操作交给常用/最近目录模块。"""
        self.path_presets.pin_target_path(path)

    def unpin_target_path(self, path: str) -> None:
        """保留旧的控制器入口，实际取消固定交给常用/最近目录模块。"""
        self.path_presets.unpin_target_path(path)

    def move_pinned_target(self, path: str, delta: int) -> None:
        """保留旧的控制器入口，实际排序调整交给常用/最近目录模块。"""
        self.path_presets.move_pinned_target(path, delta)

    def open_redundancy_scan(self) -> None:
        """打开冗余帧扫描工具；若在工具里移动了来源目录下的文件，回来后刷新对比。"""
        dialog = RedundancyDialog(default_root=self.state.left_root_path or "", parent=self.window)
        dialog.exec()
        scanned_root = normalize_path(dialog.scanned_root())
        if dialog.moved_anything and scanned_root and scanned_root == normalize_path(self.state.left_root_path):
            self.refresh_compare()

    def open_transfer_history(self) -> None:
        """打开传输历史与一键回滚窗口；若回滚命中当前目标目录则清除提交列表并刷新对比。"""
        if self._scan_in_progress or self._transfer_in_progress:
            return
        dialog = TransferHistoryDialog(
            history_store=self.history_store,
            current_target_root=self.state.right_root_path or "",
            parent=self.window,
        )
        try:
            dialog.exec()
            rolled_back_targets = set(dialog.rolled_back_targets)
        finally:
            dialog.deleteLater()
        if rolled_back_targets:
            self.transfer_panel.append_log("已完成传输历史回滚。", "success")
            if normalize_path(self.state.right_root_path) in rolled_back_targets:
                self.transfer_coordinator.clear_last_transferred()
                self.refresh_compare()

    def open_default_paths_setup(self, *, first_run: bool = False) -> bool:
        """打开默认路径配置弹窗，支持修改备份目录与常用目标目录；返回是否已保存修改。"""
        if self._scan_in_progress or self._transfer_in_progress:
            return False
        enabled, backup_dir = self.source_target_bar.backup_config()
        dialog = FirstRunSetupDialog(
            enabled,
            backup_dir,
            self._pinned_targets,
            first_run=first_run,
            parent=self.window,
        )
        try:
            accepted = dialog.exec() == FirstRunSetupDialog.DialogCode.Accepted
            new_enabled, new_dir = dialog.result_backup_config()
            new_pinned = dialog.result_pinned_targets()
        finally:
            dialog.deleteLater()
        if first_run:
            self.settings.set_first_run_completed(True)
        if not accepted:
            return False
        self.source_target_bar.set_backup_config(new_enabled, new_dir)
        self.backup_settings.on_changed(new_enabled, new_dir, sync_settings=True)
        self._pinned_targets = new_pinned
        self.settings.save_pinned_targets(self._pinned_targets)
        self.source_target_bar.set_pinned_targets(self._pinned_targets)
        self.settings.set_first_run_completed(True)
        self.transfer_panel.append_log("已更新默认路径配置。", "info")
        return True

    def maybe_show_first_run_setup(self) -> bool:
        """首次启动且未继承老配置时自动弹出默认路径配置引导。"""
        if self.settings.needs_first_run_setup():
            return self.open_default_paths_setup(first_run=True)
        return False

    def refresh_compare(self) -> None:
        """保留旧的控制器入口，实际扫描刷新交给扫描协调器。"""
        self.scan_coordinator.refresh_compare()

    def on_conflict_target_selected(self, source_rel: str, target_rel: str) -> None:
        """保留旧的控制器入口，实际冲突目标指定交给扫描协调器。"""
        self.scan_coordinator.on_conflict_target_selected(source_rel, target_rel)

    def cancel_scan(self) -> None:
        """保留旧的控制器入口，实际取消扫描交给扫描协调器。"""
        self.scan_coordinator.cancel_scan()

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
        self.transfer_coordinator.clear_last_transferred()
        # 路径清空了，警告也一起清掉
        self.target_guard.update_warning()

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
