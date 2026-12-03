from __future__ import annotations

from PySide6.QtCore import QTime, Qt, Signal
from PySide6.QtGui import QColor, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class TransferPanel(QWidget):
    transfer_requested = Signal()
    cancel_requested = Signal()
    clear_selection_requested = Signal()
    backup_settings_requested = Signal()
    svn_commit_requested = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._busy = False
        self._has_selection = False
        self._current_file = ""
        self._current_percent = 0
        # 选择摘要里的单位：动作模式说「动作」，UI 资源模式说「资源」（见 set_ui_mode）
        self._group_unit = "动作"
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(5)

        summary_row = QHBoxLayout()
        self.selection_label = QLabel("未选择任何文件")
        self.selection_label.setProperty("selectionSummary", True)
        self.status_label = QLabel("")
        self.status_label.setProperty("secondaryText", True)
        # Stage 3-3：备份开关状态从顶部挪到底部主操作栏，点击即可打开备份设置弹窗
        self.backup_status_button = QPushButton("● 备份:开")
        self.backup_status_button.setProperty("backupStatusButton", True)
        self.backup_status_button.setProperty("backupEnabled", True)
        self.backup_status_button.setCursor(Qt.PointingHandCursor)
        self.backup_status_button.setToolTip("覆盖前自动备份 SVN 旧文件：已开启（点击调整备份设置）")
        self.details_button = QPushButton("详情")
        self.details_button.setCheckable(True)
        self.clear_button = QPushButton("清空选择")
        self.clear_button.setEnabled(False)
        self.cancel_button = QPushButton("取消传输")
        self.cancel_button.setVisible(False)
        self.svn_commit_button = QPushButton("")
        self.svn_commit_button.setProperty("svnCommitAction", True)
        self.svn_commit_button.setVisible(False)
        self.svn_commit_button.setToolTip(
            "在 TortoiseSVN 中打开提交窗口（只填好刚传输的文件路径、不会自动提交；未装 TortoiseSVN 时自动复制路径清单）"
        )
        self.transfer_button = QPushButton("传输预览并开始")
        self.transfer_button.setProperty("primaryAction", True)
        self.transfer_button.setEnabled(False)
        summary_row.addWidget(self.selection_label)
        summary_row.addSpacing(10)
        summary_row.addWidget(self.status_label, 1)
        summary_row.addWidget(self.backup_status_button)
        summary_row.addWidget(self.details_button)
        summary_row.addWidget(self.cancel_button)
        summary_row.addWidget(self.clear_button)
        summary_row.addWidget(self.svn_commit_button)
        summary_row.addWidget(self.transfer_button)

        self.total_progress = QProgressBar()
        self.total_progress.setTextVisible(True)
        self.total_progress.setVisible(False)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(150)
        self.log.setVisible(False)

        layout.addLayout(summary_row)
        layout.addWidget(self.total_progress)
        layout.addWidget(self.log)

        self.transfer_button.clicked.connect(self.transfer_requested.emit)
        self.cancel_button.clicked.connect(self.cancel_requested.emit)
        self.clear_button.clicked.connect(self.clear_selection_requested.emit)
        self.backup_status_button.clicked.connect(self.backup_settings_requested.emit)
        self.svn_commit_button.clicked.connect(self.svn_commit_requested.emit)
        self.details_button.toggled.connect(self.log.setVisible)

    def set_selection_summary(self, action_count: int, file_count: int, size_bytes: int) -> None:
        self._has_selection = bool(file_count)
        if not file_count:
            self.selection_label.setText("未选择任何文件")
        else:
            self.selection_label.setText(
                f"已选 {action_count} 个{self._group_unit} · {file_count} 个文件 · {self._format_size(size_bytes)}"
            )
        self.transfer_button.setEnabled(self._has_selection and not self._busy)
        self.clear_button.setEnabled(self._has_selection and not self._busy)
        self._sync_transfer_tooltip()

    def _sync_transfer_tooltip(self) -> None:
        """按钮不可点时，鼠标停上去说明原因，而不是让人以为程序坏了。"""
        if self.transfer_button.isEnabled():
            self.transfer_button.setToolTip("先打开确认窗口，检查无误后再开始传输")
        elif self._busy:
            self.transfer_button.setToolTip("正在扫描或传输，请稍候")
        else:
            self.transfer_button.setToolTip("请先在左侧勾选要传输的动作或文件（「待更新」为 0 时没有可传输的文件）")

    def set_ui_mode(self, enabled: bool) -> None:
        """切换动作 / UI 资源模式：只影响选择摘要里的单位文字。"""
        self._group_unit = "资源" if enabled else "动作"

    def set_backup_status(self, enabled: bool, backup_dir: str = "") -> None:
        """刷新底部主栏里的「● 备份:开/关」状态指示与悬停路径提示。"""
        self.backup_status_button.setText("● 备份:开" if enabled else "○ 备份:关")
        self.backup_status_button.setProperty("backupEnabled", bool(enabled))
        self.backup_status_button.style().unpolish(self.backup_status_button)
        self.backup_status_button.style().polish(self.backup_status_button)
        if enabled:
            dir_text = backup_dir or "（未设置目录）"
            self.backup_status_button.setToolTip(f"覆盖前自动备份已开启\n备份目录: {dir_text}\n点击调整备份设置")
        else:
            self.backup_status_button.setToolTip("覆盖前自动备份已关闭（点击可重新开启）")

    def append_log(self, message: str, level: str | None = None) -> None:
        timestamp = QTime.currentTime().toString("HH:mm:ss")
        resolved_level = level or self._infer_log_level(message)
        colors = {
            "info": "#5b9bd5",
            "success": "#4caf50",
            "warning": "#e0a040",
            "error": "#ff6b5e",
            "neutral": "#96A1AD",
        }
        cursor = self.log.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        if not self.log.document().isEmpty():
            cursor.insertBlock()
        text_format = QTextCharFormat()
        text_format.setForeground(QColor(colors.get(resolved_level, colors["neutral"])))
        cursor.setCharFormat(text_format)
        cursor.insertText(f"[{timestamp}] {message}")
        self.log.setTextCursor(cursor)
        self.log.ensureCursorVisible()

    def set_transfer_enabled(self, enabled: bool) -> None:
        self._busy = not enabled
        self.transfer_button.setEnabled(enabled and self._has_selection)
        self.clear_button.setEnabled(enabled and self._has_selection)
        self._sync_transfer_tooltip()

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.total_progress.setVisible(busy)
        self.cancel_button.setVisible(busy)
        if busy:
            self.clear_commit_ready()
            self.status_label.setText("正在传输")
            self.transfer_button.setText("传输中…")
            self.transfer_button.setEnabled(False)
            self.clear_button.setEnabled(False)
            self.details_button.setChecked(True)
        else:
            self.transfer_button.setText("传输预览并开始")

    def set_file_started(self, relative_path: str) -> None:
        self._current_file = relative_path
        self._current_percent = 0
        self.status_label.setText(f"正在复制: {relative_path}  (0%)")

    def set_file_progress(self, percent: int) -> None:
        self._current_percent = percent
        if self._current_file:
            self.status_label.setText(f"正在复制: {self._current_file}  ({percent}%)")

    def set_stats(self, success: int, failed: int, skipped: int) -> None:
        self.status_label.setText(f"成功 {success} · 失败 {failed} · 跳过 {skipped}")

    def set_progress(self, current: int, total: int, prefix: str = "总进度") -> None:
        self.total_progress.setRange(0, max(1, total))
        self.total_progress.setValue(current)
        self.total_progress.setFormat(f"{prefix} {current}/{total}")

    def reset_progress(self) -> None:
        self.total_progress.setRange(0, 1)
        self.total_progress.setValue(0)
        self.total_progress.setVisible(False)
        self.status_label.clear()
        self._current_file = ""
        self._current_percent = 0
        self._busy = False

    def reset_actions(self) -> None:
        self.selection_label.setText("未选择任何文件")
        self.status_label.clear()
        self.log.clear()
        self._has_selection = False
        self._current_file = ""
        self._current_percent = 0
        self.transfer_button.setEnabled(False)
        self.clear_button.setEnabled(False)
        self.clear_commit_ready()
        self._sync_transfer_tooltip()

    def set_commit_ready(self, file_count: int) -> None:
        """传输完成后在底部主操作区展示「SVN 提交这 N 个文件…」。"""
        if file_count <= 0:
            self.clear_commit_ready()
            return
        self.svn_commit_button.setText(f"SVN 提交这 {file_count} 个文件…")
        self.svn_commit_button.setVisible(True)
        self.svn_commit_button.setEnabled(True)

    def clear_commit_ready(self) -> None:
        self.svn_commit_button.setVisible(False)
        self.svn_commit_button.setText("")

    @staticmethod
    def _infer_log_level(message: str) -> str:
        if any(word in message for word in ("失败", "错误", "不存在", "校验失败")):
            return "error"
        if any(word in message for word in ("完成", "成功")):
            return "success"
        if any(word in message for word in ("警告", "跳过")):
            return "warning"
        if any(word in message for word in ("开始", "正在")):
            return "info"
        return "neutral"

    @staticmethod
    def _format_size(size: int) -> str:
        if size >= 1024 ** 3:
            return f"{size / 1024 ** 3:.2f} GB"
        if size >= 1024 ** 2:
            return f"{size / 1024 ** 2:.1f} MB"
        if size >= 1024:
            return f"{size / 1024:.1f} KB"
        return f"{size} B"
