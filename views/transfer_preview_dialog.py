from __future__ import annotations

from collections import defaultdict
from pathlib import Path, PurePosixPath

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from services.atlas_scan_service import ATLAS_PLIST, ATLAS_PNG
from services.transfer_service import TransferService
from utils.app_info import create_app_settings
from utils.svn_status import normalize_key
from views.column_tools import install_header_menu, widen_to_fit


COLUMN_COUNT = 4
DEFAULT_COLUMN_WIDTHS = [240, 540, 110, 90]
ROLE_EXTRA_NEW = Qt.UserRole + 1
ROLE_DIM_MISMATCH = Qt.UserRole + 2
# 记在「状态」列上：这个文件在 SVN 里有未提交的修改（True / False）
ROLE_SVN_CHANGED = Qt.UserRole + 3
EXTRA_TO_TARGET_DARK_BG = QColor("#ff6b5e")
EXTRA_TO_TARGET_LIGHT_BG = QColor("#d32f2f")
DIM_MISMATCH_FG = QColor("#ff9800")


class TransferPreviewDialog(QDialog):
    def __init__(
        self,
        left_root: str,
        right_root: str,
        relative_paths: list[str],
        action_map: dict[str, str] | None = None,
        backup_enabled: bool = False,
        backup_dir: str = "",
        action_statuses: dict[str, str] | None = None,
        parent: QWidget | None = None,
        *,
        target_map: dict[str, str] | None = None,
        dimension_mismatches: dict[str, tuple[tuple[int, int], tuple[int, int]]] | None = None,
        expand_atlas: bool = True,
        ui_mode: bool = False,
        name_mismatch: tuple[str, str] | None = None,
        svn_changes: dict[str, str] | None = None,
        svn_note: str = "",
    ) -> None:
        """
        name_mismatch: 来源和目标文件夹名不同时传入 (来源名, 目标名)，窗口会要求额外确认。
        svn_changes: SVN 里有未提交修改的文件 {normalize_key(完整路径): 中文说明}，来自 utils.svn_status。
        svn_note: SVN 检查被跳过时的原因（比如没装命令行工具），会用灰字显示。
        """
        super().__init__(parent)
        self.setWindowTitle("确认传输范围")
        self.resize(1040, 620)
        self.left_root = Path(left_root)
        self.right_root = Path(right_root)
        self.action_map = action_map or {}
        self._action_map_ci = {key.casefold(): val for key, val in self.action_map.items()}
        self._action_statuses_ci = {key.casefold(): val for key, val in (action_statuses or {}).items()}
        self._target_map_ci = {
            str(key).replace("\\", "/").casefold(): str(val).replace("\\", "/")
            for key, val in (target_map or {}).items()
            if val
        }
        self._dimension_mismatches_ci = {
            str(key).replace("\\", "/").casefold(): val
            for key, val in (dimension_mismatches or {}).items()
            if val
        }
        self._expand_atlas = expand_atlas
        self._ui_mode = ui_mode
        self._backup_enabled = backup_enabled
        self._backup_dir = backup_dir.strip()
        self._updating_checks = False
        self._atlas_companions: dict[QTreeWidgetItem, QTreeWidgetItem] = {}
        self._extra_fg = self._pick_extra_foreground()
        # 当前勾选的文件数，由 _update_summary 更新，_sync_confirm_button 用它判断按钮能不能点
        self._file_count = 0
        # 当前勾选的文件里，有几个在 SVN 里有未提交修改（_update_summary 更新）
        self._svn_changed_count = 0

        layout = QVBoxLayout(self)
        heading = QLabel("请确认将从来源复制到目标的文件。可以取消动作或单个文件。")
        heading.setWordWrap(True)
        self.info_label = QLabel()
        self.info_label.setProperty("selectionSummary", True)
        self.backup_hint_label = QLabel()
        self.backup_hint_label.setProperty("secondaryText", True)
        self.backup_hint_label.setWordWrap(True)
        self.extra_warning_label = QLabel()
        self.extra_warning_label.setProperty("extraWarning", True)
        self.extra_warning_label.setStyleSheet(f"color: {self._extra_fg.name()}; font-weight: 600;")
        self.extra_warning_label.setWordWrap(True)
        self.extra_warning_label.setVisible(False)
        self.dimension_warning_label = QLabel()
        self.dimension_warning_label.setStyleSheet(f"color: {DIM_MISMATCH_FG.name()}; font-weight: 600;")
        self.dimension_warning_label.setWordWrap(True)
        self.dimension_warning_label.setVisible(False)

        # —— 目标目录与来源不同名时的强提示 ——
        # 名字不一样，多半是目标选错了（选成了总目录，或者另一个角色的文件夹）。
        # 这时窗口顶部显示红字说明，并且必须先勾选确认框，「开始传输」按钮才能点。
        self._name_mismatch = name_mismatch
        self.name_mismatch_label = QLabel()
        self.name_mismatch_label.setStyleSheet(f"color: {self._extra_fg.name()}; font-weight: 600;")
        self.name_mismatch_label.setWordWrap(True)
        self.name_mismatch_checkbox = QCheckBox("我已确认目标目录无误，要写入这个与来源不同名的目录")
        if name_mismatch:
            source_name, target_name = name_mismatch
            self.name_mismatch_label.setText(
                f"⚠ 来源文件夹是「{source_name}」，目标文件夹却是「{target_name}」，名字不一样。\n"
                f"文件将写入：{self.right_root.as_posix()}\n"
                "如果目标选错了，请点「取消」，回到主界面重新选择目标目录。"
            )
        else:
            self.name_mismatch_label.setVisible(False)
            self.name_mismatch_checkbox.setVisible(False)

        # —— SVN 未提交修改的提醒 ——
        # 要覆盖的文件如果在 SVN 里有别人（或自己之前）改过但还没提交的内容，覆盖后这些内容就没了。
        # 开着「覆盖前备份」时只提醒（备份 zip 里能找回）；备份关着时还必须勾选确认框才能开始。
        self._svn_changes = svn_changes or {}
        self.svn_warning_label = QLabel()
        self.svn_warning_label.setStyleSheet(f"color: {self._extra_fg.name()}; font-weight: 600;")
        self.svn_warning_label.setWordWrap(True)
        self.svn_warning_label.setVisible(False)
        self.svn_confirm_checkbox = QCheckBox("我已确认可以覆盖这些未提交的修改（覆盖后无法找回）")
        self.svn_confirm_checkbox.setVisible(False)
        # 检查被跳过时的说明（灰字，不影响传输）
        self.svn_note_label = QLabel(f"ℹ {svn_note}" if svn_note else "")
        self.svn_note_label.setProperty("secondaryText", True)
        self.svn_note_label.setWordWrap(True)
        self.svn_note_label.setVisible(bool(svn_note))

        layout.addWidget(heading)
        layout.addWidget(self.name_mismatch_label)
        layout.addWidget(self.name_mismatch_checkbox)
        layout.addWidget(self.info_label)
        layout.addWidget(self.backup_hint_label)
        layout.addWidget(self.extra_warning_label)
        layout.addWidget(self.dimension_warning_label)
        layout.addWidget(self.svn_warning_label)
        layout.addWidget(self.svn_confirm_checkbox)
        layout.addWidget(self.svn_note_label)

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["动作 / 文件", "目标位置", "状态", "大小"])
        self.tree.setAlternatingRowColors(True)
        self.tree.setIndentation(18)
        header = self.tree.header()
        header.setStretchLastSection(False)
        for column in range(COLUMN_COUNT):
            header.setSectionResizeMode(column, QHeaderView.Interactive)
        for column, width in enumerate(self._load_column_widths()):
            self.tree.setColumnWidth(column, width)
        layout.addWidget(self.tree, 1)

        button_row = QHBoxLayout()
        self.select_all_button = QPushButton("全选")
        self.clear_button = QPushButton("全不选")
        self.confirm_button = QPushButton("开始传输")
        self.confirm_button.setProperty("primaryAction", True)
        self.cancel_button = QPushButton("取消")
        button_row.addWidget(self.select_all_button)
        button_row.addWidget(self.clear_button)
        button_row.addStretch(1)
        button_row.addWidget(self.cancel_button)
        button_row.addWidget(self.confirm_button)
        layout.addLayout(button_row)

        self._build_tree(relative_paths)
        self.tree.itemChanged.connect(self._on_item_changed)
        self.select_all_button.clicked.connect(lambda: self._set_all_checks(Qt.Checked))
        self.clear_button.clicked.connect(lambda: self._set_all_checks(Qt.Unchecked))
        self.confirm_button.clicked.connect(self.accept)
        self.cancel_button.clicked.connect(self.reject)
        # 勾选或取消确认框时，重新判断「开始传输」能不能点
        self.name_mismatch_checkbox.toggled.connect(lambda _checked: self._sync_confirm_button())
        self.svn_confirm_checkbox.toggled.connect(lambda _checked: self._sync_confirm_button())
        self._update_summary()
        # 「状态」「大小」两列：文字放不下时自动加宽（本来够宽就不动）
        self._fit_text_columns()
        # 表头右键菜单：不用拖分隔线也能调列宽
        install_header_menu(
            self.tree.header(),
            [("自动调整列宽", self._auto_fit_all_columns), ("恢复默认列宽", self._reset_column_widths)],
        )

    def _iter_items(self):
        """依次取出表格里的每一行：先是动作行，再是它下面的文件行。"""
        for group_index in range(self.tree.topLevelItemCount()):
            group = self.tree.topLevelItem(group_index)
            yield group
            for child_index in range(group.childCount()):
                yield group.child(child_index)

    def _fit_text_columns(self) -> None:
        """「状态」（第 2 列）和「大小」（第 3 列）文字显示不全时，把列加宽到刚好放得下。"""
        for column in (2, 3):
            widen_to_fit(
                self.tree,
                column,
                ((item.text(column), item.font(column).bold()) for item in self._iter_items()),
            )

    def _auto_fit_all_columns(self) -> None:
        """右键菜单「自动调整列宽」：每一列都按内容重新算宽度。"""
        for column in range(COLUMN_COUNT):
            self.tree.resizeColumnToContents(column)

    def _reset_column_widths(self) -> None:
        """右键菜单「恢复默认列宽」：回到默认宽度，再保证状态文字放得下。"""
        for column, width in enumerate(DEFAULT_COLUMN_WIDTHS):
            self.tree.setColumnWidth(column, width)
        self._fit_text_columns()

    def _pick_extra_foreground(self) -> QColor:
        """深色主题用亮珊瑚红 #ff6b5e，浅色原生窗口用深红 #d32f2f 以保证对比度。"""
        widget: QWidget | None = self
        while widget is not None:
            sheet_lower = widget.styleSheet().lower()
            if "#1e2023" in sheet_lower or "#23262a" in sheet_lower:
                return EXTRA_TO_TARGET_DARK_BG
            widget = widget.parentWidget()
        app = QApplication.instance()
        if isinstance(app, QApplication):
            app_sheet_lower = app.styleSheet().lower()
            if "#1e2023" in app_sheet_lower or "#23262a" in app_sheet_lower:
                return EXTRA_TO_TARGET_DARK_BG
        if self.palette().color(self.backgroundRole()).lightness() < 128:
            return EXTRA_TO_TARGET_DARK_BG
        return EXTRA_TO_TARGET_LIGHT_BG

    def done(self, result: int) -> None:  # type: ignore[override]
        self._save_column_widths()
        super().done(result)

    def _load_column_widths(self) -> list[int]:
        saved = create_app_settings().value("transferPreview/columnWidths") or []
        if isinstance(saved, str):
            saved = [saved]
        try:
            widths = [int(value) for value in saved]
        except (TypeError, ValueError):
            widths = []
        if len(widths) == COLUMN_COUNT and all(width > 0 for width in widths):
            return widths
        return list(DEFAULT_COLUMN_WIDTHS)

    def _save_column_widths(self) -> None:
        widths = [self.tree.columnWidth(column) for column in range(COLUMN_COUNT)]
        create_app_settings().setValue("transferPreview/columnWidths", widths)

    def selected_paths(self) -> list[str]:
        paths: list[str] = []
        for group_index in range(self.tree.topLevelItemCount()):
            group = self.tree.topLevelItem(group_index)
            for child_index in range(group.childCount()):
                child = group.child(child_index)
                if child.checkState(0) == Qt.Checked:
                    relative_path = child.data(0, Qt.UserRole)
                    if relative_path:
                        paths.append(str(relative_path))
        return sorted(set(paths))

    def _resolve_action_group(self, relative_path: str) -> str:
        if relative_path in self.action_map:
            return self.action_map[relative_path]
        rel_ci = relative_path.casefold()
        if rel_ci in self._action_map_ci:
            return self._action_map_ci[rel_ci]
        rel_obj = Path(relative_path)
        name = rel_obj.name
        lower = name.lower()
        if lower.endswith(ATLAS_PNG):
            partner_name = f"{name[: -len(ATLAS_PNG)]}{ATLAS_PLIST}"
        elif lower.endswith(ATLAS_PLIST):
            partner_name = f"{name[: -len(ATLAS_PLIST)]}{ATLAS_PNG}"
        else:
            partner_name = ""
        if partner_name:
            partner_rel = (rel_obj.parent / partner_name).as_posix()
            if partner_rel in self.action_map:
                return self.action_map[partner_rel]
            partner_ci = partner_rel.casefold()
            if partner_ci in self._action_map_ci:
                return self._action_map_ci[partner_ci]
        return rel_obj.parent.as_posix()

    def _is_existing_target_action(
        self,
        action_path: str,
        entries: list[tuple[str, Path, Path]],
        target_dir_path: Path,
    ) -> bool:
        key = action_path.casefold()
        if key in self._action_statuses_ci:
            return self._action_statuses_ci[key] == "different"
        if any(target.exists() and target.is_file() for _rel, _source, target in entries):
            return True
        if action_path not in {"", "."} and target_dir_path.is_dir():
            try:
                return any(entry.is_file() for entry in target_dir_path.iterdir())
            except OSError:
                return False
        return False

    def _build_tree(self, relative_paths: list[str]) -> None:
        self._atlas_companions.clear()
        left_resolved = self.left_root.resolve()
        right_resolved = self.right_root.resolve()
        if self._expand_atlas:
            expanded_paths = TransferService.expand_atlas_paths(left_resolved, relative_paths)
        else:
            expanded_paths = sorted(
                {str(path).replace("\\", "/") for path in relative_paths if str(path).strip()}
            )

        groups: dict[str, list[tuple[str, str, Path, Path]]] = defaultdict(list)
        for relative_path in expanded_paths:
            target_rel = self._target_map_ci.get(relative_path.casefold(), relative_path)
            source = TransferService._safe_join(left_resolved, relative_path)
            target = TransferService._safe_join(right_resolved, target_rel)
            if source is None or target is None or not source.is_file():
                continue
            if self._ui_mode:
                group_key = PurePosixPath(target_rel).parent.as_posix()
            else:
                group_key = self._resolve_action_group(relative_path)
            groups[group_key].append((relative_path, target_rel, source, target))

        bold_font = QFont(self.tree.font())
        bold_font.setBold(True)

        self._updating_checks = True
        try:
            for action_path, entries in sorted(groups.items()):
                parent = QTreeWidgetItem(self.tree)
                if self._ui_mode:
                    group_label = "根目录" if action_path in {"", "."} else action_path
                else:
                    group_label = Path(action_path).name or action_path
                parent.setText(0, group_label)
                target_dir_path = (
                    right_resolved
                    if action_path in {"", "."}
                    else (TransferService._safe_join(right_resolved, action_path) or (right_resolved / Path(action_path)))
                )
                target_dir = target_dir_path.as_posix()
                parent.setText(1, target_dir)
                parent.setToolTip(1, target_dir)
                parent.setText(2, f"{len(entries)} 个文件")
                parent.setFlags(parent.flags() | Qt.ItemIsUserCheckable | Qt.ItemIsAutoTristate)
                parent.setCheckState(0, Qt.Checked)
                parent.setExpanded(True)

                is_existing_target = (
                    False
                    if self._ui_mode
                    else self._is_existing_target_action(
                        action_path,
                        [(rel, src, dst) for rel, _trel, src, dst in entries],
                        target_dir_path,
                    )
                )
                by_rel: dict[str, QTreeWidgetItem] = {}
                for relative_path, target_rel, source, target in entries:
                    will_overwrite = target.exists() and target.is_file()
                    is_extra_new = is_existing_target and not will_overwrite
                    dim_pair = self._dimension_mismatches_ci.get(relative_path.casefold())
                    size_bytes = source.stat().st_size
                    child = QTreeWidgetItem(parent)
                    child.setText(0, Path(relative_path).name)
                    child.setText(1, target.as_posix())
                    child.setToolTip(1, target.as_posix())
                    if dim_pair is not None:
                        (sw, sh), (tw, th) = dim_pair
                        prefix = "覆盖" if will_overwrite else "新增"
                        child.setText(2, f"{prefix} · ⚠尺寸变")
                        child.setForeground(2, DIM_MISMATCH_FG)
                        child.setFont(2, bold_font)
                        child.setToolTip(2, f"尺寸不一致预警：来源 {sw}×{sh} ≠ 目标 {tw}×{th}")
                    elif is_extra_new:
                        child.setText(2, "新增 · 多出")
                        child.setForeground(2, self._extra_fg)
                        child.setFont(2, bold_font)
                        child.setToolTip(2, "强提示：目标 SVN 已有该动作但无此同名文件，传输后将比 SVN 多出此文件")
                    else:
                        child.setText(2, "覆盖" if will_overwrite else "新增")
                    # 要覆盖的文件在 SVN 里有未提交修改：状态后面加红字提示
                    svn_label = self._svn_changes.get(normalize_key(target), "") if will_overwrite else ""
                    if svn_label:
                        # 文字尽量短，避免「状态」列放不下；完整说明在下面的悬停提示里
                        short = "冲突" if svn_label == "有冲突" else "未提交"
                        child.setText(2, f"{child.text(2)} · ⚠SVN{short}")
                        child.setForeground(2, self._extra_fg)
                        child.setFont(2, bold_font)
                        child.setToolTip(2, f"这个文件在 SVN 里{svn_label}，覆盖后这些修改会被替换")
                    child.setData(2, ROLE_SVN_CHANGED, bool(svn_label))
                    child.setText(3, self._format_size(size_bytes))
                    child.setData(0, Qt.UserRole, relative_path)
                    child.setData(2, Qt.UserRole, will_overwrite)
                    child.setData(2, ROLE_EXTRA_NEW, is_extra_new)
                    child.setData(2, ROLE_DIM_MISMATCH, dim_pair is not None)
                    child.setData(3, Qt.UserRole, size_bytes)
                    child.setToolTip(
                        0,
                        f"来源: {relative_path}\n目标: {target_rel}" if target_rel != relative_path else relative_path,
                    )
                    child.setFlags(child.flags() | Qt.ItemIsUserCheckable)
                    child.setCheckState(0, Qt.Checked)
                    by_rel[relative_path] = child

                if self._expand_atlas:
                    by_rel_ci = {rel_key.casefold(): item for rel_key, item in by_rel.items()}
                    for rel_key, item in by_rel.items():
                        rel_obj = Path(rel_key)
                        lower = rel_obj.name.lower()
                        if not lower.endswith(ATLAS_PNG):
                            continue
                        stem = rel_obj.name[: -len(ATLAS_PNG)]
                        partner_rel = (rel_obj.parent / f"{stem}{ATLAS_PLIST}").as_posix()
                        partner_item = by_rel_ci.get(partner_rel.casefold())
                        if partner_item is not None:
                            self._atlas_companions[item] = partner_item
                            self._atlas_companions[partner_item] = item
        finally:
            self._updating_checks = False

    def _on_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if self._updating_checks or column != 0:
            return
        self._updating_checks = True
        try:
            if item.parent() is None:
                state = item.checkState(0)
                if state in {Qt.Checked, Qt.Unchecked}:
                    for index in range(item.childCount()):
                        item.child(index).setCheckState(0, state)
            else:
                companion = self._atlas_companions.get(item)
                if companion is not None and companion.checkState(0) != item.checkState(0):
                    companion.setCheckState(0, item.checkState(0))
                self._sync_parent(item.parent())
        finally:
            self._updating_checks = False
        self._update_summary()

    def _sync_parent(self, parent: QTreeWidgetItem) -> None:
        checked = sum(parent.child(index).checkState(0) == Qt.Checked for index in range(parent.childCount()))
        if checked == 0:
            parent.setCheckState(0, Qt.Unchecked)
        elif checked == parent.childCount():
            parent.setCheckState(0, Qt.Checked)
        else:
            parent.setCheckState(0, Qt.PartiallyChecked)

    def _set_all_checks(self, state: Qt.CheckState) -> None:
        self._updating_checks = True
        try:
            for group_index in range(self.tree.topLevelItemCount()):
                group = self.tree.topLevelItem(group_index)
                group.setCheckState(0, state)
                for child_index in range(group.childCount()):
                    group.child(child_index).setCheckState(0, state)
        finally:
            self._updating_checks = False
        self._update_summary()

    def _update_summary(self) -> None:
        action_count = 0
        file_count = 0
        overwrite_count = 0
        total_bytes = 0
        extra_new_count = 0
        extra_action_count = 0
        dim_mismatch_count = 0
        svn_changed_count = 0
        bold_font = QFont(self.tree.font())
        bold_font.setBold(True)
        for group_index in range(self.tree.topLevelItemCount()):
            group = self.tree.topLevelItem(group_index)
            group_has_selection = False
            group_extra = 0
            for child_index in range(group.childCount()):
                child = group.child(child_index)
                if child.checkState(0) != Qt.Checked:
                    continue
                group_has_selection = True
                file_count += 1
                if bool(child.data(2, Qt.UserRole)):
                    overwrite_count += 1
                if bool(child.data(2, ROLE_EXTRA_NEW)):
                    group_extra += 1
                if bool(child.data(2, ROLE_DIM_MISMATCH)):
                    dim_mismatch_count += 1
                if bool(child.data(2, ROLE_SVN_CHANGED)):
                    svn_changed_count += 1
                total_bytes += int(child.data(3, Qt.UserRole) or 0)
            action_count += int(group_has_selection)
            extra_new_count += group_extra
            extra_action_count += int(group_extra > 0)
            if group_extra > 0:
                group.setText(2, f"{group.childCount()} 个 · 多{group_extra}")
                group.setForeground(2, self._extra_fg)
                group.setFont(2, bold_font)
                group.setToolTip(2, f"强提示：该已存在动作勾选了 {group_extra} 个会比 SVN 多出的文件")
            else:
                group.setText(2, f"{group.childCount()} 个文件")
                group.setData(2, Qt.ForegroundRole, None)
                group.setData(2, Qt.FontRole, None)
                group.setToolTip(2, "")
        new_count = file_count - overwrite_count
        group_unit = "个分组" if self._ui_mode else "个动作"
        self.info_label.setText(
            f"将传输 {action_count} {group_unit} · {file_count} 个文件（覆盖 {overwrite_count} · 新增 {new_count}）· {self._format_size(total_bytes)}"
        )
        if not self._backup_enabled:
            self.backup_hint_label.setText("传输前备份：未开启（可在顶部勾选“覆盖前备份 SVN 旧文件”）")
        elif file_count == 0:
            self.backup_hint_label.setText(f"传输前备份：已开启 → {self._backup_dir or '未设置目录'}")
        elif overwrite_count == 0:
            self.backup_hint_label.setText("传输前备份：已开启 · 本次全为新增文件，无需生成备份 zip")
        else:
            self.backup_hint_label.setText(
                f"传输前备份：已开启（方案 A）· 覆盖前将先打包 {overwrite_count} 个旧文件 zip 到 {self._backup_dir or '未设置目录'}"
            )
        if extra_new_count > 0:
            self.extra_warning_label.setText(
                f"⚠ 注意：其中 {extra_action_count} 个已存在动作包含 {extra_new_count} 个未覆盖同名旧文件的新增文件，传输后目标目录会比 SVN 多出这些文件。"
            )
            self.extra_warning_label.setVisible(True)
        else:
            self.extra_warning_label.clear()
            self.extra_warning_label.setVisible(False)
        if dim_mismatch_count > 0:
            self.dimension_warning_label.setText(
                f"⚠ 尺寸不一致预警：已勾选的文件中有 {dim_mismatch_count} 张图片的分辨率与目标旧图不同，请确认切图规格无误。"
            )
            self.dimension_warning_label.setVisible(True)
        else:
            self.dimension_warning_label.clear()
            self.dimension_warning_label.setVisible(False)
        self._update_svn_warning(svn_changed_count)
        self._file_count = file_count
        self._sync_confirm_button()

    def _update_svn_warning(self, count: int) -> None:
        """根据「勾选的文件里有几个在 SVN 有未提交修改」更新红字提醒和确认框。"""
        self._svn_changed_count = count
        if count:
            if self._backup_enabled:
                tail = "覆盖前备份会先把它们打包进 zip，需要时可以找回。"
            else:
                tail = (
                    "「覆盖前备份 SVN 旧文件」没有开启，覆盖后这些修改无法找回！"
                    "建议先在 TortoiseSVN 里确认或提交，或者开启覆盖前备份。"
                )
            self.svn_warning_label.setText(
                f"⚠ 有 {count} 个要覆盖的文件在 SVN 里有未提交的修改（可能是同事或你自己之前改的），覆盖后会被替换。{tail}"
            )
            self.svn_warning_label.setVisible(True)
        else:
            self.svn_warning_label.clear()
            self.svn_warning_label.setVisible(False)
        # 只有「有未提交修改」而且「没开备份」时，才需要额外勾选确认
        self.svn_confirm_checkbox.setVisible(count > 0 and not self._backup_enabled)

    def _sync_confirm_button(self) -> None:
        """「开始传输」能不能点：
        - 至少勾了 1 个文件；
        - 目标与来源不同名时，必须勾选「我已确认目标目录无误」；
        - 要覆盖 SVN 未提交的修改、又没开备份时，必须勾选「我已确认可以覆盖」。
        """
        can_start = self._file_count > 0
        if self._name_mismatch and not self.name_mismatch_checkbox.isChecked():
            can_start = False
        needs_svn_confirm = self._svn_changed_count > 0 and not self._backup_enabled
        if needs_svn_confirm and not self.svn_confirm_checkbox.isChecked():
            can_start = False
        self.confirm_button.setEnabled(can_start)

    @staticmethod
    def _format_size(size: int) -> str:
        if size >= 1024 ** 3:
            return f"{size / 1024 ** 3:.2f} GB"
        if size >= 1024 ** 2:
            return f"{size / 1024 ** 2:.1f} MB"
        if size >= 1024:
            return f"{size / 1024:.1f} KB"
        return f"{size} B"
