"""传输协调器。

这个类负责 SVN 本地修改检查、传输确认窗口、备份进度回调和传输进度回调。
主控制器原文件过长，所以把这一组职责拆到这里。self._host 是主控制器宿主，
用于访问界面、服务和线程管理。host.state 会在清空界面时整体替换，因此这里
每次都现取 self._host.state，不缓存 state。传输状态字段暂时留在主控制器，
因为关闭窗口、界面忙碌状态和测试兼容入口仍由主控制器统一管理。

这个类必须继承 QObject：后台线程发出的信号，只有连到住在主线程的 QObject 上，
回调才会回到主线程执行；界面控件只能在主线程操作，否则程序会直接崩溃。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QTimer, Qt, Slot
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from models.sync_options import SYNC_MODE_AUTO, SYNC_MODE_UI
from services.backup_service import BackupService
from utils.cancel_token import CancellationToken
from utils.path_matcher import normalize_path
from utils.svn_status import SvnCheckResult, SvnCommitLaunchResult, check_local_changes, launch_tortoise_commit
from utils.transfer_history import TransferHistoryEntry
from views.transfer_preview_dialog import TransferPreviewDialog
from workers.transfer_worker import TransferWorker

if TYPE_CHECKING:
    from controllers.main_controller import MainController


class TransferCoordinator(QObject):
    """负责一次传输从确认、备份到完成回调的协调。"""

    def __init__(self, host: "MainController") -> None:
        super().__init__(host)
        self._host = host
        # 记录本次传输每个源文件对应的目标绝对路径，完成后直接交给 TortoiseSVN 提交窗口
        self._current_job_targets: dict[str, str] = {}
        self._current_job_items: dict[str, tuple[str, bool, int]] = {}
        self._current_backup_zip: str = ""
        self._current_overwritten_rel: list[str] = []
        self._current_added_rel: list[str] = []
        self._current_failed_rel: list[str] = []
        self._current_transferred_bytes: int = 0
        self._current_left_root: str = ""
        self._current_right_root: str = ""
        self._current_mode: str = SYNC_MODE_AUTO
        self._last_transferred_targets: list[str] = []

    def _check_svn_local_changes(self) -> SvnCheckResult:
        """检查目标目录里有哪些文件在 SVN 有未提交的修改，并把结果写进日志。

        检查一般不到 1 秒；期间鼠标显示为等待状态，最多等 15 秒，超时就跳过。
        """
        host = self._host
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            result = check_local_changes(host.state.right_root_path)
        finally:
            # 不管检查成功还是出错，都要把鼠标恢复正常
            QApplication.restoreOverrideCursor()
        if result.note:
            host.transfer_panel.append_log(result.note, "info")
        if result.changes:
            host.transfer_panel.append_log(
                f"SVN 检查：目标目录里有 {len(result.changes)} 个文件存在未提交的修改，请在确认窗口中留意。",
                "warning",
            )
        return result

    def _build_transfer_metadata(
        self,
    ) -> tuple[dict[str, str], dict[str, tuple[tuple[int, int], tuple[int, int]]]]:
        """从当前动作清单整理目标映射和尺寸不一致信息。"""
        target_map: dict[str, str] = {}
        dimension_mismatches: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {}
        for action in self._host.state.action_items:
            for file_item in action.file_diffs:
                if file_item.resolved_target_relative_path != file_item.relative_path:
                    target_map[file_item.relative_path] = (
                        file_item.resolved_target_relative_path
                    )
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
        """显示传输确认窗口；窗口 parent 使用宿主组合的主窗口。"""
        host = self._host
        paths = sorted(host.state.selected_file_paths)
        if not paths:
            QMessageBox.information(host.window, "提示", "请先勾选要传输的动作或文件。")
            return
        backup_enabled, backup_dir = host.source_target_bar.backup_config()
        is_ui_mode = host.state.sync_options.mode == SYNC_MODE_UI
        target_map, dimension_mismatches = self._build_transfer_metadata()
        # 覆盖前检查 SVN 本地修改（只读、不联网）；找不到 svn 命令时自动跳过，不影响传输
        svn_result = self._check_svn_local_changes()
        dialog = TransferPreviewDialog(
            host.state.left_root_path,
            host.state.right_root_path,
            paths,
            host.action_diff_service.file_to_action(host.state.action_items),
            backup_enabled=backup_enabled,
            backup_dir=backup_dir,
            action_statuses={
                a.relative_path: a.status for a in host.state.action_items
            },
            parent=host.window,
            target_map=target_map or None,
            dimension_mismatches=dimension_mismatches or None,
            expand_atlas=not is_ui_mode,
            ui_mode=is_ui_mode,
            # 来源和目标不同名时，确认窗口会显示红字并要求勾选「我已确认」
            name_mismatch=host.target_guard.name_mismatch(),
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
        host.action_diff_panel.set_selected_paths(set(final_paths))
        self._start_transfer(final_paths)

    def _start_transfer(self, relative_paths: list[str]) -> None:
        """创建传输任务，初始化界面状态并启动工作线程。"""
        host = self._host
        is_ui_mode = host.state.sync_options.mode == SYNC_MODE_UI
        target_map, _ = self._build_transfer_metadata()
        job = host.transfer_service.build_job_for_files(
            host.state.left_root_path,
            host.state.right_root_path,
            relative_paths,
            target_map=target_map or None,
            expand_atlas=not is_ui_mode,
        )
        if job.total_files == 0:
            QMessageBox.information(host.window, "提示", "选中范围内没有可复制文件。")
            return
        backup_enabled, backup_dir = host.source_target_bar.backup_config()
        if backup_enabled:
            try:
                backup_dir = BackupService.validate_backup_dir(
                    host.state.left_root_path, host.state.right_root_path, backup_dir
                )
            except ValueError as exc:
                host.transfer_panel.append_log(f"传输前备份校验失败: {exc}", "error")
                QMessageBox.warning(host.window, "备份目录不可用", str(exc))
                return
        host.transfer_panel.reset_progress()
        self._current_job_targets = {item.relative_path: item.target_path for item in job.items}
        self._current_job_items = {}
        for item in job.items:
            target_rel = (item.effective_target_relative_path or item.relative_path).replace("\\", "/")
            existed = Path(item.target_path).is_file()
            try:
                src_path = Path(item.source_path)
                file_size = src_path.stat().st_size if src_path.is_file() else 0
            except OSError:
                file_size = 0
            self._current_job_items[item.relative_path] = (target_rel, existed, file_size)
        self._current_backup_zip = ""
        self._current_overwritten_rel = []
        self._current_added_rel = []
        self._current_failed_rel = []
        self._current_transferred_bytes = 0
        self._current_left_root = normalize_path(host.state.left_root_path)
        self._current_right_root = normalize_path(host.state.right_root_path)
        self._current_mode = host.state.sync_options.mode
        self._last_transferred_targets.clear()
        host.transfer_panel.clear_commit_ready()
        host._backup_aborted = False
        host._backup_aborted_reason = ""
        host._transfer_in_progress = True
        host._transfer_cancel_token = CancellationToken()
        host.transfer_panel.set_busy(True)
        host.source_target_bar.set_busy(True)
        host.action_diff_panel.set_controls_enabled(False)
        host._success = 0
        host._failed = 0
        host._skipped = 0
        host.transfer_panel.append_log(
            f"开始传输，共 {job.total_files} 个文件。", "info"
        )
        self._run_transfer_worker(
            TransferWorker(
                job,
                cancel_token=host._transfer_cancel_token,
                backup_enabled=backup_enabled,
                backup_dir=backup_dir,
                left_root=host.state.left_root_path,
                right_root=host.state.right_root_path,
            )
        )

    def cancel_transfer(self) -> None:
        """请求取消当前传输。"""
        if self._host._transfer_cancel_token:
            self._host._transfer_cancel_token.cancel()
            self._host.transfer_panel.append_log("正在取消传输…", "warning")

    def _run_transfer_worker(self, worker: TransferWorker) -> None:
        """连接传输信号；线程簿记仍由主控制器维护。"""
        host = self._host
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
        # 回调在上面按原版顺序连接，线程退出和线程簿记交给主控制器。
        host._run_transfer_thread(worker)

    # ---- 备份阶段回调 ----
    @Slot(int)
    def _on_backup_started(self, total_files: int) -> None:
        """显示备份开始状态。"""
        self._host.transfer_panel.set_progress(0, total_files, prefix="备份进度")
        self._host.transfer_panel.status_label.setText(
            f"正在备份旧文件 (0/{total_files})"
        )
        self._host.transfer_panel.append_log(
            f"开始传输前备份：共 {total_files} 个将被覆盖的目标旧文件。", "info"
        )

    @Slot(int, int, str)
    def _on_backup_progress(self, current: int, total: int, relative_path: str) -> None:
        """更新备份进度和当前文件。"""
        self._host.transfer_panel.set_progress(current, total, prefix="备份进度")
        self._host.transfer_panel.status_label.setText(
            f"正在备份旧文件: {relative_path} ({current}/{total})"
        )

    @Slot(bool, str, int, int)
    def _on_backup_finished(
        self, created: bool, zip_path: str, file_count: int, total_bytes: int
    ) -> None:
        """记录备份完成信息。"""
        if created:
            if zip_path:
                self._current_backup_zip = normalize_path(zip_path)
            self._host.transfer_panel.append_log(
                f"传输前备份完成：{file_count} 个旧文件 ({self._host._format_size(total_bytes)}) -> {zip_path}",
                "success",
            )

    @Slot(str)
    def _on_backup_skipped(self, reason: str) -> None:
        """记录备份跳过原因。"""
        self._host.transfer_panel.append_log(f"传输前备份：{reason}", "info")

    @Slot(str)
    def _on_backup_failed(self, message: str) -> None:
        """记录备份失败并标记本次传输中止。"""
        self._host._backup_aborted = True
        self._host._backup_aborted_reason = message

    # ---- 传输阶段回调 ----
    @Slot(int)
    def _on_job_started(self, total_files: int) -> None:
        """初始化传输总数和进度条。"""
        self._host._total_files = total_files
        self._host.transfer_panel.set_progress(0, total_files)

    @Slot(int, str, int)
    def _on_file_started(
        self, index: int, relative_path: str, total_bytes: int
    ) -> None:
        """显示当前开始复制的文件。"""
        host = self._host
        host.transfer_panel.set_file_started(relative_path)
        host.transfer_panel.append_log(
            f"[{index}/{host._total_files}] 开始复制: {relative_path} ({host._format_size(total_bytes)})",
            "info",
        )

    @Slot(int, int)
    def _on_progress_changed(self, copied: int, total: int) -> None:
        """更新当前文件的复制进度。"""
        # 只更新进度条，不改动 status_label（避免反复冲掉文件名/统计）
        if total:
            self._host.transfer_panel.set_file_progress(copied * 100 // total)

    @Slot(int, str, bool)
    def _on_file_finished(self, index: int, relative_path: str, success: bool) -> None:
        """记录单个文件完成结果并更新统计。"""
        host = self._host
        item_info = self._current_job_items.get(relative_path)
        target_rel = item_info[0] if item_info else relative_path.replace("\\", "/")
        existed = item_info[1] if item_info else False
        file_size = item_info[2] if item_info else 0
        if success:
            host._success += 1
            self._current_transferred_bytes += file_size
            if existed:
                if target_rel not in self._current_overwritten_rel:
                    self._current_overwritten_rel.append(target_rel)
            elif target_rel not in self._current_added_rel:
                self._current_added_rel.append(target_rel)
            target_abs = self._current_job_targets.get(relative_path)
            if not target_abs and host.state.right_root_path:
                target_abs = str(Path(host.state.right_root_path) / relative_path)
            if target_abs and target_abs not in self._last_transferred_targets:
                self._last_transferred_targets.append(target_abs)
        else:
            host._failed += 1
            if target_rel not in self._current_failed_rel:
                self._current_failed_rel.append(target_rel)
        host.transfer_panel.set_progress(index, host._total_files)
        host.transfer_panel.set_stats(host._success, host._failed, host._skipped)
        host.transfer_panel.append_log(
            f"[{index}/{host._total_files}] {'完成' if success else '失败'}: {relative_path}",
            "success" if success else "error",
        )

    @Slot(str)
    def _on_transfer_error(self, message: str) -> None:
        """记录传输错误。"""
        self._host.transfer_panel.append_log(message, "error")

    @Slot(int, int, int)
    def _on_job_completed(self, success: int, failed: int, skipped: int) -> None:
        """收尾传输状态并按原流程触发重新扫描。"""
        host = self._host
        host._transfer_in_progress = False
        host._transfer_cancel_token = None
        host.transfer_panel.set_stats(success, failed, skipped)
        if host._backup_aborted:
            reason = host._backup_aborted_reason or "未知错误"
            host._backup_aborted = False
            host._backup_aborted_reason = ""
            host.transfer_panel.set_busy(False)
            host.transfer_panel.set_transfer_enabled(True)
            host.source_target_bar.set_busy(False)
            host.action_diff_panel.set_controls_enabled(True)
            if not host._closing:
                QMessageBox.critical(
                    host.window,
                    "传输前备份失败",
                    f"备份失败，已中止本次传输（目标目录文件未被修改）：\n{reason}",
                )
            return
        was_cancelled = skipped > 0
        host.transfer_panel.append_log(
            f"传输已取消（成功 {success} · 失败 {failed} · 跳过 {skipped}）。"
            if was_cancelled
            else "传输完成，正在重新扫描。",
            "warning" if was_cancelled else ("success" if failed == 0 else "warning"),
        )
        host.transfer_panel.set_busy(False)
        host.source_target_bar.set_busy(False)
        host.action_diff_panel.set_controls_enabled(True)
        host.transfer_panel.set_transfer_enabled(True)
        if success > 0 or failed > 0:
            self._record_transfer_history(skipped=skipped)
        if success > 0 and self._last_transferred_targets and not host._closing:
            host.transfer_panel.set_commit_ready(len(self._last_transferred_targets))
        else:
            host.transfer_panel.clear_commit_ready()
        # 取消或窗口关闭时不复扫，避免用户等待
        if not was_cancelled and not host._closing:
            QTimer.singleShot(0, host.refresh_compare)

    def _record_transfer_history(self, *, skipped: int) -> None:
        """将本次实际传输结果写入本地历史记录；写盘失败只记日志，不阻塞收尾。"""
        host = self._host
        if not self._current_right_root:
            return
        entry = TransferHistoryEntry(
            entry_id=uuid.uuid4().hex[:12],
            timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            mode=self._current_mode or SYNC_MODE_AUTO,
            left_root=self._current_left_root,
            right_root=self._current_right_root,
            backup_zip=self._current_backup_zip,
            overwritten_files=tuple(self._current_overwritten_rel),
            added_files=tuple(self._current_added_rel),
            failed_files=tuple(self._current_failed_rel),
            skipped_count=skipped,
            total_bytes=self._current_transferred_bytes,
        )
        try:
            host.history_store.append(entry)
        except OSError as exc:
            host.transfer_panel.append_log(f"保存传输历史失败（不影响已复制的文件）：{exc}", "warning")

    def clear_last_transferred(self) -> None:
        """目标切换或界面清空时，清除上一次的可提交文件列表并收起提交按钮。"""
        self._last_transferred_targets.clear()
        self._host.transfer_panel.clear_commit_ready()

    def open_svn_commit(self) -> SvnCommitLaunchResult:
        """用刚传输成功的文件打开 TortoiseSVN 提交窗口（不自动提交；未安装时复制路径）。"""
        host = self._host
        result = launch_tortoise_commit(self._last_transferred_targets)
        if result.fallback_copied and self._last_transferred_targets:
            QApplication.clipboard().setText("\n".join(self._last_transferred_targets))
        level = "success" if result.launched else ("info" if result.fallback_copied else "warning")
        host.transfer_panel.append_log(result.message, level)
        return result
