"""首次启动与可随时调整的默认路径配置弹窗。"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from services.backup_service import default_backup_dir
from utils.default_paths_config import load_external_defaults
from utils.path_matcher import normalize_path
from utils.pinned_paths import add_pinned_path, dedupe_pinned_paths


class FirstRunSetupDialog(QDialog):
    """首次使用引导或随时从「工具 → 默认路径配置」编辑备份目录与常用目标目录。"""

    def __init__(
        self,
        backup_enabled: bool,
        backup_dir: str,
        pinned_targets: Sequence[str],
        *,
        first_run: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._first_run = first_run
        self.setWindowTitle("首次使用配置 · 默认路径" if first_run else "默认路径配置")
        self.resize(700, 480)
        self.setMinimumSize(620, 420)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        intro = QLabel(
            "请确认备份目录与常用目标目录；以后随时可在顶部「工具 → 默认路径配置」重新调整。"
            "团队分发时也可在程序旁放置 default_paths.json 预填默认配置。"
        )
        intro.setWordWrap(True)
        intro.setProperty("secondaryText", True)
        layout.addWidget(intro)

        backup_group = QGroupBox("覆盖前备份设置")
        backup_layout = QVBoxLayout(backup_group)
        self.backup_enabled_checkbox = QCheckBox("覆盖目标文件前自动备份为 zip")
        self.backup_enabled_checkbox.setChecked(bool(backup_enabled))
        backup_layout.addWidget(self.backup_enabled_checkbox)

        backup_row = QHBoxLayout()
        backup_row.addWidget(QLabel("备份目录"))
        self.backup_dir_edit = QLineEdit(normalize_path(backup_dir.strip()) if backup_dir.strip() else "")
        self.backup_dir_edit.setPlaceholderText("请选择独立的绝对路径，例如 D:/Work/MMY-Backups")
        self.browse_backup_button = QPushButton("浏览…")
        self.reset_backup_button = QPushButton("恢复默认")
        self.reset_backup_button.setToolTip("恢复为当前系统文档目录下的默认备份路径（或外部 default_paths.json 配置）")
        backup_row.addWidget(self.backup_dir_edit, 1)
        backup_row.addWidget(self.browse_backup_button)
        backup_row.addWidget(self.reset_backup_button)
        backup_layout.addLayout(backup_row)
        layout.addWidget(backup_group)

        pinned_group = QGroupBox("常用目标目录（可选，用于快捷切换角色目录或 SVN 总目录）")
        pinned_layout = QVBoxLayout(pinned_group)
        self.pinned_tree = QTreeWidget()
        self.pinned_tree.setColumnCount(1)
        self.pinned_tree.setHeaderLabels(["常用目标目录路径"])
        self.pinned_tree.setRootIsDecorated(False)
        self.pinned_tree.setAlternatingRowColors(True)
        self.pinned_tree.setSelectionMode(QTreeWidget.SingleSelection)
        self.pinned_tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        pinned_layout.addWidget(self.pinned_tree, 1)

        pinned_btn_row = QHBoxLayout()
        self.add_pinned_button = QPushButton("添加目录…")
        self.remove_pinned_button = QPushButton("移除选中")
        pinned_btn_row.addWidget(self.add_pinned_button)
        pinned_btn_row.addWidget(self.remove_pinned_button)
        pinned_btn_row.addStretch(1)
        pinned_layout.addLayout(pinned_btn_row)
        layout.addWidget(pinned_group, 1)

        button_row = QHBoxLayout()
        self.import_config_button = QPushButton("导入 JSON 配置…")
        self.import_config_button.setToolTip("从 default_paths.json 文件导入默认备份目录和常用目标目录")
        self.skip_button = QPushButton("暂不设置" if first_run else "取消")
        self.save_button = QPushButton("保存并开始" if first_run else "保存设置")
        self.save_button.setProperty("primaryAction", True)
        button_row.addWidget(self.import_config_button)
        button_row.addStretch(1)
        button_row.addWidget(self.skip_button)
        button_row.addWidget(self.save_button)
        layout.addLayout(button_row)

        self._set_pinned_items(dedupe_pinned_paths(pinned_targets))

        self.browse_backup_button.clicked.connect(self._on_browse_backup)
        self.reset_backup_button.clicked.connect(self._on_reset_backup)
        self.add_pinned_button.clicked.connect(self._on_add_pinned)
        self.remove_pinned_button.clicked.connect(self._on_remove_pinned)
        self.pinned_tree.currentItemChanged.connect(lambda _c, _p: self._sync_pinned_buttons())
        self.import_config_button.clicked.connect(self._on_import_config)
        self.skip_button.clicked.connect(self.reject)
        self.save_button.clicked.connect(self._on_save_clicked)

    def _set_pinned_items(self, paths: Sequence[str]) -> None:
        self.pinned_tree.clear()
        for path in dedupe_pinned_paths(paths):
            item = QTreeWidgetItem([path])
            item.setData(0, Qt.UserRole, path)
            self.pinned_tree.addTopLevelItem(item)
        self._sync_pinned_buttons()

    def _sync_pinned_buttons(self) -> None:
        self.remove_pinned_button.setEnabled(self.pinned_tree.currentItem() is not None)

    def _on_browse_backup(self) -> None:
        current = self.backup_dir_edit.text().strip() or default_backup_dir()
        chosen = QFileDialog.getExistingDirectory(self, "选择覆盖前备份目录", current)
        if chosen:
            self.backup_dir_edit.setText(normalize_path(chosen))

    def _on_reset_backup(self) -> None:
        self.backup_dir_edit.setText(default_backup_dir())

    def _on_add_pinned(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "选择要添加的常用目标目录", "")
        if not chosen:
            return
        updated, changed = add_pinned_path(self.result_pinned_targets(), chosen)
        if changed:
            self._set_pinned_items(updated)

    def _on_remove_pinned(self) -> None:
        current = self.pinned_tree.currentItem()
        if current is None:
            return
        index = self.pinned_tree.indexOfTopLevelItem(current)
        if index >= 0:
            self.pinned_tree.takeTopLevelItem(index)
        self._sync_pinned_buttons()

    def import_from_json_file(self, config_path: str | Path) -> bool:
        """从指定 default_paths.json 加载配置并填入界面；无有效字段时返回 False。"""
        defaults = load_external_defaults(config_path)
        if not defaults.backup_dir and not defaults.pinned_targets:
            return False
        if defaults.backup_dir:
            self.backup_dir_edit.setText(defaults.backup_dir)
        if defaults.pinned_targets:
            merged = dedupe_pinned_paths([*self.result_pinned_targets(), *defaults.pinned_targets])
            self._set_pinned_items(merged)
        return True

    def _on_import_config(self) -> None:
        chosen, _filter = QFileDialog.getOpenFileName(
            self,
            "导入默认路径配置文件",
            "",
            "JSON 文件 (*.json);;所有文件 (*.*)",
        )
        if not chosen:
            return
        if not self.import_from_json_file(chosen):
            QMessageBox.warning(
                self,
                "配置文件无效",
                f"未能在所选文件中读取到有效的 backup_dir 或 pinned_targets：\n{chosen}",
            )

    def _on_save_clicked(self) -> None:
        if self.backup_enabled_checkbox.isChecked():
            raw_dir = self.backup_dir_edit.text().strip()
            if not raw_dir or not Path(raw_dir).is_absolute():
                QMessageBox.warning(
                    self,
                    "备份目录无效",
                    "启用覆盖前备份时，请填写完整的绝对路径作为备份目录。",
                )
                return
        self.accept()

    def result_backup_config(self) -> tuple[bool, str]:
        raw_dir = self.backup_dir_edit.text().strip()
        return self.backup_enabled_checkbox.isChecked(), normalize_path(raw_dir) if raw_dir else ""

    def result_pinned_targets(self) -> list[str]:
        items: list[str] = []
        for index in range(self.pinned_tree.topLevelItemCount()):
            item = self.pinned_tree.topLevelItem(index)
            text = str(item.text(0) or "").strip()
            if text:
                items.append(normalize_path(text))
        return dedupe_pinned_paths(items)
