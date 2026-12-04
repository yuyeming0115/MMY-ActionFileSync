"""传输历史与一键回滚对话框。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from models.sync_options import SYNC_MODE_UI
from services.rollback_service import RollbackService
from utils.app_settings import KEY_TRANSFER_HISTORY_COLUMNS, AppSettings
from utils.path_matcher import normalize_path
from utils.transfer_history import TransferHistoryEntry, TransferHistoryStore
from views.column_tools import install_header_menu, widen_to_fit

COLUMN_COUNT = 6
DEFAULT_COLUMN_WIDTHS = [150, 210, 145, 130, 145, 90]
ROLE_ENTRY_ID = Qt.UserRole + 1


class TransferHistoryDialog(QDialog):
    """查看历次传输记录与对应备份 zip，并支持按记录一键回滚。"""

    def __init__(
        self,
        history_store: TransferHistoryStore,
        current_target_root: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.history_store = history_store
        self.rollback_service = RollbackService()
        self._current_target_norm = normalize_path(current_target_root)
        self.rolled_back_targets: set[str] = set()
        self._entries: list[TransferHistoryEntry] = []
        self._visible_entries: list[TransferHistoryEntry] = []

        self.setWindowTitle("传输历史与一键回滚")
        self.resize(1040, 660)
        self.setMinimumSize(860, 520)

        layout = QVBoxLayout(self)

        header_row = QHBoxLayout()
        title = QLabel("历次传输记录（回滚仅还原对应备份 zip 中的被覆盖旧文件，并保留备份 zip 供二次排查）")
        title.setProperty("secondaryText", True)
        self.count_label = QLabel("")
        self.count_label.setProperty("secondaryText", True)
        header_row.addWidget(title, 1)
        header_row.addWidget(self.count_label)
        layout.addLayout(header_row)

        filter_row = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setClearButtonEnabled(True)
        self.search_input.setPlaceholderText("按时间、目录或文件名筛选历史记录…")
        filter_row.addWidget(self.search_input, 1)
        layout.addLayout(filter_row)

        self.history_tree = QTreeWidget()
        self.history_tree.setColumnCount(COLUMN_COUNT)
        self.history_tree.setHeaderLabels(["时间", "目标目录", "文件变更", "备份状态", "回滚状态", "模式"])
        self.history_tree.setRootIsDecorated(False)
        self.history_tree.setAlternatingRowColors(True)
        self.history_tree.setSelectionMode(QTreeWidget.SingleSelection)
        header = self.history_tree.header()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setStretchLastSection(False)
        for col, width in enumerate(self._load_column_widths()):
            self.history_tree.setColumnWidth(col, width)
        install_header_menu(
            header,
            [("自动调整列宽", self._auto_fit_all_columns), ("恢复默认列宽", self._reset_column_widths)],
        )

        detail_widget = QWidget()
        detail_layout = QVBoxLayout(detail_widget)
        detail_layout.setContentsMargins(0, 6, 0, 0)
        detail_layout.setSpacing(6)

        self.detail_info_label = QLabel("请选择一条传输记录查看详情。")
        self.detail_info_label.setWordWrap(True)
        self.detail_info_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        detail_layout.addWidget(self.detail_info_label)

        self.remove_added_checkbox = QCheckBox("同时移除本次新增文件")
        self.remove_added_checkbox.setVisible(False)
        self.remove_added_checkbox.setToolTip(
            "默认只从备份 zip 恢复被覆盖的旧文件，不会删除本次新增的文件；勾选此项才一并删除本次新增的文件（绝不删除文件夹或 .svn）。"
        )
        detail_layout.addWidget(self.remove_added_checkbox)

        self.files_tree = QTreeWidget()
        self.files_tree.setColumnCount(2)
        self.files_tree.setHeaderLabels(["相对路径", "本次操作"])
        self.files_tree.setRootIsDecorated(False)
        self.files_tree.setAlternatingRowColors(True)
        files_header = self.files_tree.header()
        files_header.setSectionResizeMode(0, QHeaderView.Stretch)
        files_header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        detail_layout.addWidget(self.files_tree, 1)

        splitter = QSplitter(Qt.Vertical)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self.history_tree)
        splitter.addWidget(detail_widget)
        splitter.setSizes([280, 250])
        layout.addWidget(splitter, 1)

        button_row = QHBoxLayout()
        self.open_zip_dir_button = QPushButton("打开备份目录")
        self.open_target_dir_button = QPushButton("打开目标目录")
        self.delete_record_button = QPushButton("删除记录")
        self.rollback_button = QPushButton("一键回滚")
        self.rollback_button.setProperty("dangerAction", True)
        self.close_button = QPushButton("关闭")

        button_row.addWidget(self.open_zip_dir_button)
        button_row.addWidget(self.open_target_dir_button)
        button_row.addWidget(self.delete_record_button)
        button_row.addStretch(1)
        button_row.addWidget(self.rollback_button)
        button_row.addWidget(self.close_button)
        layout.addLayout(button_row)

        self.search_input.textChanged.connect(lambda _text: self._apply_filter())
        self.history_tree.currentItemChanged.connect(lambda _cur, _prev: self._on_selection_changed())
        self.remove_added_checkbox.toggled.connect(lambda _checked: self._sync_action_buttons())
        self.open_zip_dir_button.clicked.connect(self._open_backup_zip_dir)
        self.open_target_dir_button.clicked.connect(self._open_target_dir)
        self.delete_record_button.clicked.connect(self.delete_selected_record)
        self.rollback_button.clicked.connect(self.rollback_selected)
        self.close_button.clicked.connect(self.accept)

        self.reload()

    def reload(self, select_entry_id: str = "") -> None:
        """从磁盘重新加载历史记录并刷新列表。"""
        self._entries = self.history_store.load()
        self._apply_filter(select_entry_id=select_entry_id)

    def _is_dark_theme(self) -> bool:
        widget: QWidget | None = self
        while widget is not None:
            sheet_lower = widget.styleSheet().lower()
            if "#1e2023" in sheet_lower or "#23262a" in sheet_lower:
                return True
            widget = widget.parentWidget()
        app = QApplication.instance()
        if isinstance(app, QApplication):
            app_sheet_lower = app.styleSheet().lower()
            if "#1e2023" in app_sheet_lower or "#23262a" in app_sheet_lower:
                return True
        return self.palette().color(self.backgroundRole()).lightness() < 128

    @staticmethod
    def _matches_filter(entry: TransferHistoryEntry, query: str) -> bool:
        if not query:
            return True
        haystacks = [
            entry.timestamp,
            entry.left_root,
            entry.right_root,
            entry.backup_zip,
            entry.mode,
            entry.rolled_back_at,
            *entry.overwritten_files,
            *entry.added_files,
            *entry.failed_files,
        ]
        return any(query in text.casefold() for text in haystacks if text)

    def _apply_filter(self, select_entry_id: str = "") -> None:
        current_id = select_entry_id
        if not current_id:
            selected = self._selected_entry()
            current_id = selected.entry_id if selected is not None else ""

        query = self.search_input.text().strip().casefold()
        self._visible_entries = [entry for entry in self._entries if self._matches_filter(entry, query)]
        self.history_tree.clear()

        dark = self._is_dark_theme()
        ok_color = QColor("#66bb6a") if dark else QColor("#2e7d32")
        warn_color = QColor("#ff9800") if dark else QColor("#e65100")
        err_color = QColor("#ff6b5e") if dark else QColor("#d32f2f")
        muted_color = QColor("#96A1AD") if dark else QColor("#666666")

        item_to_select: QTreeWidgetItem | None = None
        for entry in self._visible_entries:
            is_current = bool(
                self._current_target_norm
                and normalize_path(entry.right_root) == self._current_target_norm
            )
            target_text = f"{entry.target_name}（当前）" if is_current else entry.target_name
            change_parts = [f"覆盖 {len(entry.overwritten_files)}", f"新增 {len(entry.added_files)}"]
            if entry.failed_files:
                change_parts.append(f"失败 {len(entry.failed_files)}")
            changes_text = " · ".join(change_parts)

            if entry.has_backup_zip:
                backup_text = "有备份 zip"
                backup_color = ok_color
            elif entry.backup_zip:
                backup_text = "备份已缺失"
                backup_color = err_color
            else:
                backup_text = "未备份"
                backup_color = muted_color

            if entry.rolled_back_at:
                rollback_text = f"已回滚 ({entry.rolled_back_at})"
                rollback_color = ok_color
            else:
                rollback_text = "未回滚"
                rollback_color = warn_color if entry.has_backup_zip else muted_color

            mode_text = "UI 资源" if entry.mode == SYNC_MODE_UI else "动作/图集"
            item = QTreeWidgetItem(
                [entry.timestamp, target_text, changes_text, backup_text, rollback_text, mode_text]
            )
            item.setData(0, ROLE_ENTRY_ID, entry.entry_id)
            item.setToolTip(1, entry.right_root)
            if entry.backup_zip:
                item.setToolTip(3, entry.backup_zip)
            item.setForeground(3, backup_color)
            item.setForeground(4, rollback_color)
            self.history_tree.addTopLevelItem(item)
            if current_id and entry.entry_id == current_id:
                item_to_select = item

        self.count_label.setText(f"共 {len(self._visible_entries)} / {len(self._entries)} 条")
        self._fit_text_columns()

        if item_to_select is None and self.history_tree.topLevelItemCount() > 0:
            item_to_select = self.history_tree.topLevelItem(0)
        if item_to_select is not None:
            self.history_tree.setCurrentItem(item_to_select)
        else:
            self._on_selection_changed()

    def _selected_entry(self) -> TransferHistoryEntry | None:
        item = self.history_tree.currentItem()
        if item is None:
            return None
        entry_id = item.data(0, ROLE_ENTRY_ID)
        for entry in self._visible_entries:
            if entry.entry_id == entry_id:
                return entry
        return None

    def _on_selection_changed(self) -> None:
        entry = self._selected_entry()
        self.files_tree.clear()
        self.remove_added_checkbox.setChecked(False)
        if entry is None:
            self.remove_added_checkbox.setVisible(False)
            self.detail_info_label.setText(
                "暂无传输历史记录。完成一次传输后会自动记录在这里。"
                if not self._entries
                else "当前筛选条件下没有匹配的记录。"
            )
            self._sync_action_buttons()
            return

        if entry.has_backup_zip:
            zip_status = f"{entry.backup_zip}（可用）"
        elif entry.backup_zip:
            zip_status = f"{entry.backup_zip}（文件已不存在）"
        else:
            zip_status = "本次传输未生成备份 zip"

        info_lines = [
            f"来源目录：{entry.left_root or '（未记录）'}",
            f"目标目录：{entry.right_root}",
            f"备份文件：{zip_status}",
        ]
        if entry.rolled_back_at:
            note = f" · {entry.rollback_note}" if entry.rollback_note else ""
            info_lines.append(f"回滚状态：已于 {entry.rolled_back_at} 回滚{note}")
        self.detail_info_label.setText("\n".join(info_lines))

        if entry.added_files:
            self.remove_added_checkbox.setText(
                f"同时移除本次新增的 {len(entry.added_files)} 个文件（仅删文件，不删目录）"
            )
            self.remove_added_checkbox.setVisible(True)
        else:
            self.remove_added_checkbox.setVisible(False)

        dark = self._is_dark_theme()
        overwritten_color = QColor("#e0a040") if dark else QColor("#b26a00")
        added_color = QColor("#66bb6a") if dark else QColor("#2e7d32")
        failed_color = QColor("#ff6b5e") if dark else QColor("#d32f2f")

        for rel in entry.overwritten_files:
            row = QTreeWidgetItem([rel, "覆盖已有文件（可从备份 zip 还原）"])
            row.setForeground(1, overwritten_color)
            self.files_tree.addTopLevelItem(row)
        for rel in entry.added_files:
            row = QTreeWidgetItem([rel, "新增文件（备份 zip 不含）"])
            row.setForeground(1, added_color)
            self.files_tree.addTopLevelItem(row)
        for rel in entry.failed_files:
            row = QTreeWidgetItem([rel, "传输失败"])
            row.setForeground(1, failed_color)
            self.files_tree.addTopLevelItem(row)

        self._sync_action_buttons()

    def _sync_action_buttons(self) -> None:
        entry = self._selected_entry()
        if entry is None:
            self.open_zip_dir_button.setEnabled(False)
            self.open_target_dir_button.setEnabled(False)
            self.delete_record_button.setEnabled(False)
            self.rollback_button.setEnabled(False)
            return

        zip_parent_exists = bool(entry.backup_zip and Path(entry.backup_zip).parent.is_dir())
        target_exists = bool(entry.right_root and Path(entry.right_root).is_dir())
        can_rollback = entry.has_backup_zip or (
            self.remove_added_checkbox.isChecked() and bool(entry.added_files)
        )
        self.open_zip_dir_button.setEnabled(zip_parent_exists)
        self.open_target_dir_button.setEnabled(target_exists)
        self.delete_record_button.setEnabled(True)
        self.rollback_button.setEnabled(can_rollback)

    def _open_backup_zip_dir(self) -> None:
        entry = self._selected_entry()
        if entry is None or not entry.backup_zip:
            return
        folder = Path(entry.backup_zip).parent
        if folder.is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def _open_target_dir(self) -> None:
        entry = self._selected_entry()
        if entry is None or not entry.right_root:
            return
        folder = Path(entry.right_root)
        if folder.is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def delete_selected_record(self) -> None:
        """只删除历史列表记录，绝不删除磁盘上的备份 zip 或目标目录文件。"""
        entry = self._selected_entry()
        if entry is None:
            return
        reply = QMessageBox.question(
            self,
            "确认删除历史记录",
            f"确定从历史列表中移除 {entry.timestamp} 对「{entry.target_name}」的记录吗？\n\n"
            "仅清除列表记录，不会删除磁盘上的备份 zip 或目标目录文件。",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        self.history_store.remove(entry.entry_id)
        self.reload()

    def rollback_selected(self) -> None:
        """对当前选中记录执行一键回滚。"""
        entry = self._selected_entry()
        if entry is None:
            return
        remove_added = self.remove_added_checkbox.isChecked() and bool(entry.added_files)
        if not entry.has_backup_zip and not remove_added:
            QMessageBox.warning(
                self,
                "无法回滚",
                "该记录没有可用的备份 zip，且未勾选移除新增文件，无法执行回滚。",
            )
            return

        confirm_lines = [
            f"确认将目标目录恢复到 {entry.timestamp} 传输前的状态吗？",
            f"目标目录：{entry.right_root}",
        ]
        if entry.has_backup_zip:
            zip_name = Path(entry.backup_zip).name
            confirm_lines.append(
                f"将从备份 {zip_name} 还原 {len(entry.overwritten_files)} 个被覆盖的旧文件。"
            )
        if remove_added:
            confirm_lines.append(
                f"同时将删除本次新增的 {len(entry.added_files)} 个文件（不删文件夹或 .svn）。"
            )
        confirm_lines.append("\n回滚后仍会保留原备份 zip，方便核对或恢复。")

        reply = QMessageBox.question(
            self,
            "确认一键回滚",
            "\n".join(confirm_lines),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        try:
            result = self.rollback_service.rollback_entry(entry, remove_added=remove_added)
        except (FileNotFoundError, ValueError, OSError) as exc:
            QMessageBox.critical(self, "回滚失败", f"回滚未能执行：\n{exc}")
            return

        note_parts = [f"还原 {result.restored_count} 个"]
        if remove_added:
            note_parts.append(f"移除新增 {result.removed_count} 个")
        if result.failed_count:
            note_parts.append(f"失败 {result.failed_count} 个")
        note = " · ".join(note_parts)

        rolled_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.history_store.mark_rolled_back(entry.entry_id, rolled_at, note)
        self.rolled_back_targets.add(normalize_path(entry.right_root))
        self.reload(select_entry_id=entry.entry_id)

        msg = f"回滚完成：已从备份还原 {result.restored_count} 个文件"
        if remove_added:
            msg += f"，移除 {result.removed_count} 个新增文件"
        if result.missing_added_files:
            msg += f"（另有 {len(result.missing_added_files)} 个新增文件已不存在）"
        if not result.ok:
            failed_preview = "\n".join(f"- {rel}: {err}" for rel, err in result.failed_items[:5])
            QMessageBox.warning(
                self,
                "回滚部分完成",
                f"{msg}。\n\n以下 {result.failed_count} 个文件处理失败：\n{failed_preview}",
            )
            return
        QMessageBox.information(self, "回滚完成", f"{msg}。")

    def _fit_text_columns(self) -> None:
        items = [self.history_tree.topLevelItem(i) for i in range(self.history_tree.topLevelItemCount())]
        for column in range(COLUMN_COUNT):
            widen_to_fit(
                self.history_tree,
                column,
                ((item.text(column), item.font(column).bold()) for item in items),
            )

    def _auto_fit_all_columns(self) -> None:
        for column in range(COLUMN_COUNT):
            self.history_tree.resizeColumnToContents(column)

    def _reset_column_widths(self) -> None:
        for column, width in enumerate(DEFAULT_COLUMN_WIDTHS):
            self.history_tree.setColumnWidth(column, width)
        self._fit_text_columns()

    def done(self, result: int) -> None:  # type: ignore[override]
        self._save_column_widths()
        super().done(result)

    def _load_column_widths(self) -> list[int]:
        return AppSettings().column_widths(KEY_TRANSFER_HISTORY_COLUMNS, COLUMN_COUNT, DEFAULT_COLUMN_WIDTHS)

    def _save_column_widths(self) -> None:
        widths = [self.history_tree.columnWidth(column) for column in range(COLUMN_COUNT)]
        AppSettings().save_column_widths(KEY_TRANSFER_HISTORY_COLUMNS, widths)
