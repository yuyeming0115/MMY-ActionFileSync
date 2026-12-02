"""动作 × 朝向二维矩阵视图：Stage 3-1 核心界面组件。

为什么要把清单改造成矩阵：
角色动画的数据结构天然是「动作 × 朝向 × 帧」。以前把所有动作/朝向摊平在一张一维列表里，
还要额外配两排快捷按钮（朝向快捷按钮、动作快捷按钮），既占高度，又容易和状态筛选混淆。
改成二维矩阵后：
1. 行代表动作（attack / idle / run…），列代表朝向（E / N / NW / S / SE…）；
2. 点格子主体只切换右侧预览，点勾选框 / 行头 / 列头只修改传输勾选（共享同一份 SelectionStore）；
3. 双击任意格子可就地展开底部文件明细抽屉，逐帧勾选或排除个别文件。
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path, PurePosixPath
import re

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QKeySequence, QPainter, QPainterPath, QPen, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTableWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from models.action_diff import ActionDiffItem, FileDiffItem
from models.selection_store import ALL, NONE, PARTIAL, SelectionStore
from views.flow_layout import ButtonRowArea

# 状态配色与清单保持同一视觉语义，避免用户在矩阵和列表之间切换时重新记忆颜色
_MATRIX_STATUS_STYLES = {
    "different": {
        "bg": "rgba(224, 160, 64, 0.16)",
        "border": "rgba(224, 160, 64, 0.42)",
        "fg": "#f0b85c",
        "label": "内容变更",
    },
    "only_left": {
        "bg": "rgba(76, 175, 80, 0.16)",
        "border": "rgba(76, 175, 80, 0.42)",
        "fg": "#66bb6a",
        "label": "新增待传",
    },
    "same": {
        "bg": "#25292e",
        "border": "#32373d",
        "fg": "#7e8994",
        "label": "已一致",
    },
    "only_right": {
        "bg": "rgba(185, 133, 217, 0.12)",
        "border": "rgba(185, 133, 217, 0.35)",
        "fg": "#b985d9",
        "label": "仅 SVN 有",
    },
    "unknown": {
        "bg": "#25292e",
        "border": "#3A3F46",
        "fg": "#96A1AD",
        "label": "无法判断",
    },
}

_DETAIL_STATUS_LABELS = {
    "only_left": ("新增", "#66bb6a"),
    "different": ("内容变更", "#f0b85c"),
    "same": ("已一致", "#7e8994"),
    "only_right": ("仅 SVN 有", "#b985d9"),
    "unknown": ("无法判断", "#96A1AD"),
}

_NATURAL_CHUNK_RE = re.compile(r"(\d+)")


def _natural_sort_key(text: str) -> tuple[tuple[int, object], ...]:
    """自然排序键：让 attack_2 排在 attack_10 前面。"""
    parts = _NATURAL_CHUNK_RE.split(text.casefold())
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part)
        for part in parts
        if part
    )


def _format_size(size: int) -> str:
    if size >= 1024 ** 3:
        return f"{size / 1024 ** 3:.2f} GB"
    if size >= 1024 ** 2:
        return f"{size / 1024 ** 2:.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B" if size else "—"


class _CheckableHeaderView(QHeaderView):
    """支持三态复选框的自定义表头（用于行头按动作勾选、列头按朝向勾选）。"""

    def __init__(self, orientation: Qt.Orientation, parent: QWidget | None = None) -> None:
        super().__init__(orientation, parent)
        self._states: dict[int, tuple[str, bool]] = {}
        self._hover_section: int = -1
        self.setSectionsClickable(True)
        self.setHighlightSections(False)
        self.setMouseTracking(True)
        if orientation == Qt.Horizontal:
            self.setDefaultAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        else:
            self.setDefaultAlignment(Qt.AlignVCenter | Qt.AlignLeft)

    def set_section_state(self, index: int, state: str, enabled: bool) -> None:
        self._states[index] = (state, enabled)
        self.viewport().update()

    def clear_states(self) -> None:
        self._states.clear()
        self.viewport().update()

    def sectionSizeFromContents(self, logicalIndex: int) -> QSize:  # type: ignore[override]
        base = super().sectionSizeFromContents(logicalIndex)
        model = self.model()
        text = ""
        if model is not None:
            raw = model.headerData(logicalIndex, self.orientation(), Qt.DisplayRole)
            text = "" if raw is None else str(raw)
        # paintSection 对行头/选中列头会加粗绘制，测量宽度必须同步用粗体字体，避免 ride_idle 右侧被裁
        bold_font = QFont(self.font())
        bold_font.setBold(True)
        metrics = QFontMetrics(bold_font)
        text_width = metrics.horizontalAdvance(text)
        wanted_width = 7 + 13 + 6 + text_width + 14
        wanted_height = max(28, metrics.height() + 10)
        return QSize(max(base.width(), wanted_width), max(base.height(), wanted_height))

    def mouseMoveEvent(self, event) -> None:  # type: ignore[override]
        section = self.logicalIndexAt(event.position().toPoint())
        if section != self._hover_section:
            self._hover_section = section
            self.viewport().update()
        _state, enabled = self._states.get(section, (NONE, False))
        if section >= 0 and enabled and self.isEnabled():
            self.setCursor(Qt.PointingHandCursor)
        else:
            self.unsetCursor()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # type: ignore[override]
        if self._hover_section != -1:
            self._hover_section = -1
            self.viewport().update()
        self.unsetCursor()
        super().leaveEvent(event)

    def paintSection(self, painter: QPainter, rect: QRect, logicalIndex: int) -> None:  # type: ignore[override]
        if not rect.isValid():
            return
        state, enabled = self._states.get(logicalIndex, (NONE, False))
        hovered = enabled and self.isEnabled() and logicalIndex == self._hover_section

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)

        bg = QColor("#323840" if hovered else "#2A2E33")
        painter.fillRect(rect, bg)
        painter.setPen(QColor("#3A3F46"))
        painter.drawLine(rect.bottomLeft(), rect.bottomRight())
        painter.drawLine(rect.topRight(), rect.bottomRight())

        box_size = 13
        box_x = rect.x() + 7
        box_y = rect.y() + (rect.height() - box_size) // 2
        box_rect = QRect(box_x, box_y, box_size, box_size)

        if not enabled or not self.isEnabled():
            painter.setPen(QPen(QColor("#454B52"), 1.0))
            painter.setBrush(QColor("#1E2023"))
            painter.drawRoundedRect(box_rect, 2.0, 2.0)
        elif state == ALL:
            painter.setPen(QPen(QColor("#D4AF37"), 1.0))
            painter.setBrush(QColor("#D4AF37"))
            painter.drawRoundedRect(box_rect, 2.0, 2.0)
            check = QPainterPath()
            check.moveTo(box_x + 3.0, box_y + 6.8)
            check.lineTo(box_x + 5.6, box_y + 9.4)
            check.lineTo(box_x + 10.2, box_y + 3.8)
            painter.setPen(QPen(QColor("#1E2023"), 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            painter.drawPath(check)
        elif state == PARTIAL:
            painter.setPen(QPen(QColor("#D4AF37"), 1.2))
            painter.setBrush(QColor("#1E2023"))
            painter.drawRoundedRect(box_rect, 2.0, 2.0)
            painter.setPen(QPen(QColor("#D4AF37"), 2.0, Qt.SolidLine, Qt.RoundCap))
            painter.drawLine(box_x + 3, box_y + box_size // 2, box_x + box_size - 3, box_y + box_size // 2)
        else:
            painter.setPen(QPen(QColor("#6B737D"), 1.0))
            painter.setBrush(QColor("#1E2023"))
            painter.drawRoundedRect(box_rect, 2.0, 2.0)

        model = self.model()
        label = ""
        if model is not None:
            raw = model.headerData(logicalIndex, self.orientation(), Qt.DisplayRole)
            label = "" if raw is None else str(raw)
        text_rect = rect.adjusted(7 + box_size + 6, 0, -4, 0)
        elided = self.fontMetrics().elidedText(label, Qt.ElideRight, max(10, text_rect.width()))
        if not enabled or not self.isEnabled():
            painter.setPen(QColor("#7E8790"))
        elif hovered or state != NONE:
            painter.setPen(QColor("#E8E4D9"))
        else:
            painter.setPen(QColor("#C8CED6"))
        font = self.font()
        font.setBold(self.orientation() == Qt.Vertical or state != NONE)
        painter.setFont(font)
        painter.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft, elided)
        painter.restore()


class _MatrixCellWidget(QFrame):
    """矩阵中的单个「动作 × 朝向」格子。

    约定三种状态：
    - action 为 None：该朝向不存在此动作，画成虚线空格（—），不可点击。
    - matches_filter 为 False：该格子被顶部筛选或搜索词隐藏，淡化展示为「·」，避免误导勾选。
    - matches_filter 为 True：展示变化计数与复选框；点格子主体切换预览，点复选框修改传输选择。
    """

    clicked = Signal(str)
    double_clicked = Signal(str)
    check_toggled = Signal(str, bool)

    def __init__(
        self,
        action: ActionDiffItem | None,
        *,
        direction: str,
        matches_filter: bool,
        current_filter_label: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("matrixCell")
        self.action_item = action
        self.direction = direction
        self.matches_filter = matches_filter and action is not None
        self._is_current = False
        self._updating_check = False

        self.setFixedHeight(30)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 2, 6, 2)
        layout.setSpacing(4)

        self.checkbox = QCheckBox(self)
        self.checkbox.setObjectName("matrixCellCheck")
        self.checkbox.setText("")
        # tristate 保持 False：用户点击只会全选/全取消；半选态由代码按文件仓库同步设置
        self.checkbox.setTristate(False)
        self.checkbox.setFocusPolicy(Qt.NoFocus)
        self.checkbox.setStyleSheet(
            """
            QCheckBox#matrixCellCheck { background: transparent; spacing: 0; }
            QCheckBox#matrixCellCheck::indicator {
                width: 13px; height: 13px; border-radius: 2px;
                border: 1px solid #6B737D; background: #1E2023;
            }
            QCheckBox#matrixCellCheck::indicator:hover {
                border-color: #D4AF37;
            }
            QCheckBox#matrixCellCheck::indicator:checked,
            QCheckBox#matrixCellCheck::indicator:indeterminate {
                background: #D4AF37; border: 1px solid #D4AF37;
            }
            """
        )
        self.badge_label = QLabel(self)
        self.badge_label.setAlignment(Qt.AlignCenter)
        # 标签不截获鼠标事件，保证点在文字上也能触发整个格子的单击预览与双击明细
        self.badge_label.setAttribute(Qt.WA_TransparentForMouseEvents, True)

        layout.addWidget(self.checkbox)
        layout.addWidget(self.badge_label, 1)

        self._configure_visuals(current_filter_label)
        self.checkbox.clicked.connect(self._on_checkbox_clicked)

    def _configure_visuals(self, current_filter_label: str) -> None:
        action = self.action_item
        if action is None:
            self.checkbox.setVisible(False)
            self.badge_label.setText("—")
            self.setToolTip(f"{self.direction}：该朝向不存在此动作")
            self._apply_cell_style(
                bg="transparent",
                border="1px dashed #3A3F46",
                fg="#5A6068",
                bold=False,
            )
            return

        if not self.matches_filter:
            self.checkbox.setVisible(False)
            self.badge_label.setText("·")
            status_name = _MATRIX_STATUS_STYLES.get(action.status, {}).get("label", action.status)
            self.setToolTip(
                f"{self.direction} · {action.action_name}（{status_name}）\n"
                f"当前「{current_filter_label}」筛选已将其隐藏，切到「全部」或对应筛选可查看。"
            )
            self._apply_cell_style(
                bg="#202327",
                border="1px solid #2A2E33",
                fg="#555C65",
                bold=False,
            )
            return

        self.setCursor(Qt.PointingHandCursor)
        can_transfer = action.transfer_file_count > 0
        self.checkbox.setVisible(can_transfer)
        self.checkbox.setEnabled(can_transfer)

        style = _MATRIX_STATUS_STYLES.get(action.status, _MATRIX_STATUS_STYLES["unknown"])
        bg = style["bg"]
        fg = style["fg"]
        border = f"1px solid {style['border']}"
        bold = False
        if action.status in ("different", "only_left"):
            badge_text = action.change_summary
        elif action.status == "same":
            badge_text = "="
        elif action.status == "only_right":
            badge_text = "SVN"
        else:
            badge_text = "?"

        counts = action.change_counts
        if action.adds_extra_to_existing_target:
            fg = "#ff6b5e"
            border = "1px solid rgba(255, 107, 94, 0.55)"
            bold = True
        elif action.status == "different" and counts["only_right"] > 0:
            # 来源缺帧（SVN 有而来源未导出）：用紫色边框+醒目紫色字提醒，不会删除 SVN 旧文件但需确认
            bg = "rgba(185, 133, 217, 0.16)"
            fg = "#d7a8f5"
            border = "1px solid rgba(185, 133, 217, 0.68)"
            bold = True

        self.badge_label.setText(badge_text)
        self._base_bg = bg
        self._base_border = border
        self._base_fg = fg
        self._base_bold = bold
        self.setToolTip(self._build_tooltip(action, style["label"]))
        self._refresh_border_style()

    def _build_tooltip(self, action: ActionDiffItem, status_label: str) -> str:
        lines = [f"{self.direction} · {action.action_name}（{status_label}）"]
        counts = action.change_counts
        if counts["only_right"] > 0 and action.status == "different":
            lines.append(f"⚠ 来源缺少 {counts['only_right']} 个文件（SVN 原文件不会被删除）")
        if counts["only_left"]:
            lines.append(f"+{counts['only_left']} 个新增文件，SVN 里还没有")
        if counts["different"]:
            lines.append(f"~{counts['different']} 个内容变更文件，传输会覆盖旧文件")
        if counts["only_right"] and action.status != "different":
            lines.append(f"-{counts['only_right']} 个仅 SVN 有文件，不会被删除")
        if action.adds_extra_to_existing_target:
            lines.append(f"强提示：SVN 已有该动作，传输会额外多出 {counts['only_left']} 个新文件")
        if action.transfer_size_bytes:
            lines.append(f"待传大小：{_format_size(action.transfer_size_bytes)}")
        lines.append("单击切换预览 · 勾选框选择传输 · 双击查看文件明细")
        return "\n".join(lines)

    def _apply_cell_style(self, *, bg: str, border: str, fg: str, bold: bool) -> None:
        weight = "600" if bold else "500"
        self.setStyleSheet(
            f"""
            QFrame#matrixCell {{
                background: {bg};
                border: {border};
                border-radius: 5px;
            }}
            QFrame#matrixCell QLabel {{
                background: transparent;
                border: none;
                color: {fg};
                font-size: 12px;
                font-weight: {weight};
            }}
            """
        )

    def _refresh_border_style(self) -> None:
        if not self.matches_filter:
            return
        border = "2px solid #5b9bd5" if self._is_current else self._base_border
        self._apply_cell_style(
            bg=self._base_bg,
            border=border,
            fg=self._base_fg,
            bold=self._base_bold,
        )

    def set_current(self, current: bool) -> None:
        if self._is_current == current:
            return
        self._is_current = current
        self._refresh_border_style()

    def set_check_state(self, state: str) -> None:
        if not self.checkbox.isVisible():
            return
        qt_state = {
            ALL: Qt.Checked,
            PARTIAL: Qt.PartiallyChecked,
        }.get(state, Qt.Unchecked)
        self._updating_check = True
        try:
            self.checkbox.setCheckState(qt_state)
        finally:
            self._updating_check = False

    def _on_checkbox_clicked(self, checked: bool) -> None:
        if self._updating_check or self.action_item is None or not self.matches_filter:
            return
        self.check_toggled.emit(self.action_item.relative_path, checked)

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        if (
            event.button() == Qt.LeftButton
            and self.matches_filter
            and self.action_item is not None
        ):
            self.clicked.emit(self.action_item.relative_path)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # type: ignore[override]
        if (
            event.button() == Qt.LeftButton
            and self.matches_filter
            and self.action_item is not None
        ):
            self.double_clicked.emit(self.action_item.relative_path)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class MatrixFileDrawer(QFrame):
    """双击矩阵格子时展开的文件明细抽屉，用来在需要时按单个文件/帧微调勾选。"""

    selection_modified = Signal()

    def __init__(self, selection: SelectionStore, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._selection = selection
        self._action: ActionDiffItem | None = None
        self._direction = ""
        self._updating = False

        self.setObjectName("matrixFileDrawer")
        self.setStyleSheet(
            """
            QFrame#matrixFileDrawer {
                background: #22262b;
                border: 1px solid #3A3F46;
                border-radius: 6px;
            }
            """
        )

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(6)

        header_row = QHBoxLayout()
        header_row.setSpacing(6)
        self.title_label = QLabel("文件明细")
        self.title_label.setStyleSheet("font-weight: 600; color: #E8E4D9; border: none;")
        self.select_all_button = QPushButton("全选")
        self.select_none_button = QPushButton("取消")
        self.close_button = QPushButton("收起")
        for button in (self.select_all_button, self.select_none_button, self.close_button):
            button.setStyleSheet("padding: 2px 8px; min-height: 22px; font-size: 12px;")
        header_row.addWidget(self.title_label, 1)
        header_row.addWidget(self.select_all_button)
        header_row.addWidget(self.select_none_button)
        header_row.addWidget(self.close_button)

        self.tree = QTreeWidget()
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setMaximumHeight(150)
        self.tree.setHeaderLabels(["文件", "状态", "大小"])
        header = self.tree.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)

        layout.addLayout(header_row)
        layout.addWidget(self.tree)

        self.select_all_button.clicked.connect(self._select_all_files)
        self.select_none_button.clicked.connect(self._clear_all_files)
        self.close_button.clicked.connect(self.close_drawer)
        self.tree.itemChanged.connect(self._on_item_changed)
        self.setVisible(False)

    @property
    def current_action_path(self) -> str:
        return self._action.relative_path if self._action is not None else ""

    def open_action(self, action: ActionDiffItem, direction: str) -> None:
        self._action = action
        self._direction = direction
        self._rebuild_rows()
        self.setVisible(True)

    def close_drawer(self) -> None:
        self._action = None
        self._direction = ""
        self.tree.clear()
        self.setVisible(False)

    def sync_selection(self) -> None:
        if not self.isVisible() or self._action is None:
            return
        self._updating = True
        try:
            for index in range(self.tree.topLevelItemCount()):
                item = self.tree.topLevelItem(index)
                file_item = item.data(0, Qt.UserRole)
                if isinstance(file_item, FileDiffItem) and file_item.is_transferable:
                    item.setCheckState(
                        0,
                        Qt.Checked if self._selection.contains(file_item.relative_path) else Qt.Unchecked,
                    )
        finally:
            self._updating = False
        self._update_title()

    def _rebuild_rows(self) -> None:
        self._updating = True
        try:
            self.tree.clear()
            action = self._action
            if action is None:
                return
            for file_item in action.file_diffs:
                row = QTreeWidgetItem([file_item.name, "", _format_size(file_item.size_bytes)])
                row.setData(0, Qt.UserRole, file_item)
                row.setToolTip(0, file_item.relative_path)
                status_text, status_color = _DETAIL_STATUS_LABELS.get(
                    file_item.status,
                    (file_item.status, "#96A1AD"),
                )
                row.setText(1, status_text)
                row.setForeground(1, QColor(status_color))
                row.setTextAlignment(2, Qt.AlignRight | Qt.AlignVCenter)
                if file_item.is_transferable:
                    row.setFlags(row.flags() | Qt.ItemIsUserCheckable)
                    row.setCheckState(
                        0,
                        Qt.Checked if self._selection.contains(file_item.relative_path) else Qt.Unchecked,
                    )
                else:
                    row.setFlags(row.flags() & ~Qt.ItemIsUserCheckable & ~Qt.ItemIsEnabled)
                    row.setForeground(0, QColor("#7e8994"))
                self.tree.addTopLevelItem(row)
        finally:
            self._updating = False
        self._update_title()

    def _update_title(self) -> None:
        action = self._action
        if action is None:
            return
        total = action.transfer_file_count
        picked = self._selection.count_in(item.relative_path for item in action.transferable_files)
        prefix = f"{self._direction} · " if self._direction else ""
        self.title_label.setText(
            f"文件明细 · {prefix}{action.action_name}（已选 {picked}/{total} · 共 {len(action.file_diffs)} 个文件）"
        )
        self.select_all_button.setEnabled(total > 0 and picked < total)
        self.select_none_button.setEnabled(picked > 0)

    def _on_item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        if self._updating or column != 0:
            return
        file_item = item.data(0, Qt.UserRole)
        if not isinstance(file_item, FileDiffItem) or not file_item.is_transferable:
            return
        if item.checkState(0) == Qt.Checked:
            self._selection.add({file_item.relative_path})
        else:
            self._selection.remove({file_item.relative_path})
        self._update_title()
        self.selection_modified.emit()

    def _select_all_files(self) -> None:
        if self._action is None:
            return
        self._selection.add(item.relative_path for item in self._action.transferable_files)
        self.sync_selection()
        self.selection_modified.emit()

    def _clear_all_files(self) -> None:
        if self._action is None:
            return
        self._selection.remove(item.relative_path for item in self._action.transferable_files)
        self.sync_selection()
        self.selection_modified.emit()


class ActionMatrixView(QWidget):
    """「动作 × 朝向」二维矩阵主视图（含可勾选表头、图例和文件明细抽屉）。"""

    action_selected = Signal(str)
    selection_modified = Signal()

    def __init__(self, selection: SelectionStore, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._selection = selection
        self._actions: list[ActionDiffItem] = []
        self._direction_of: Callable[[ActionDiffItem], str] = lambda _a: ""
        self._status_filter = "transfer"
        self._search_text = ""
        self._filter_labels: dict[str, str] = {
            "transfer": "待更新",
            "only_left": "新增",
            "different": "内容变更",
            "conflict": "冲突",
            "same": "已一致",
            "only_right": "仅 SVN 有",
            "unknown": "无法判断",
            "all": "全部",
        }
        self._current_action_path = ""
        self._rows: list[str] = []
        self._directions: list[str] = []
        self._cell_lookup: dict[tuple[str, str], ActionDiffItem] = {}
        self._visible_cells: dict[tuple[str, str], bool] = {}
        self._cells_by_path: dict[str, _MatrixCellWidget] = {}
        self._cell_widgets: dict[tuple[str, str], _MatrixCellWidget] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self.stack = QStackedWidget()
        self.table = QTableWidget(0, 0)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.NoSelection)
        self.table.setFocusPolicy(Qt.StrongFocus)
        self.table.setShowGrid(False)
        self.table.setCornerButtonEnabled(False)
        self.table.setStyleSheet(
            """
            QTableWidget {
                background: #1E2023;
                border: 1px solid #3A3F46;
                border-radius: 6px;
                gridline-color: transparent;
            }
            QTableWidget::item {
                padding: 2px;
                border: none;
            }
            QTableCornerButton::section {
                background: #2A2E33;
                border: 0;
                border-right: 1px solid #3A3F46;
                border-bottom: 1px solid #3A3F46;
            }
            """
        )

        self.col_header = _CheckableHeaderView(Qt.Horizontal, self.table)
        self.row_header = _CheckableHeaderView(Qt.Vertical, self.table)
        self.col_header.setStretchLastSection(False)
        self.col_header.setSectionResizeMode(QHeaderView.Interactive)
        self.row_header.setSectionResizeMode(QHeaderView.Fixed)
        self.row_header.setDefaultSectionSize(36)
        self.table.setHorizontalHeader(self.col_header)
        self.table.setVerticalHeader(self.row_header)

        self.empty_label = QLabel("尚未扫描目录")
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.setProperty("secondaryText", True)
        self.empty_label.setStyleSheet(
            "background: #23262a; border: 1px solid #3A3F46; border-radius: 6px; padding: 18px;"
        )

        self.stack.addWidget(self.table)
        self.stack.addWidget(self.empty_label)

        self.file_drawer = MatrixFileDrawer(self._selection, self)

        self.legend_bar = ButtonRowArea("矩阵图例", max_lines=2, spacing=6, min_line_padding=4)
        legend_flow = self.legend_bar.flow()
        self.legend_chips = [
            self._make_legend_chip("变更 ~帧", "rgba(224, 160, 64, 0.25)", "#f0b85c"),
            self._make_legend_chip("新增 +帧", "rgba(76, 175, 80, 0.25)", "#66bb6a"),
            self._make_legend_chip("缺帧 -帧/SVN", "rgba(185, 133, 217, 0.20)", "#d7a8f5"),
            self._make_legend_chip("多出文件", "rgba(255, 107, 94, 0.20)", "#ff6b5e"),
            self._make_legend_chip("已一致 =", "#25292e", "#96A1AD"),
            self._make_legend_chip("缺朝向 —", "transparent", "#6D7782", dashed=True),
        ]
        for chip in self.legend_chips:
            legend_flow.addWidget(chip)
        self.legend_bar.sync_height()

        hint_label = QLabel("提示：点格子切换预览，勾选框 / 行头 / 列头决定传输范围，双击格子展开文件明细。")
        hint_label.setProperty("secondaryText", True)
        hint_label.setWordWrap(True)
        hint_label.setStyleSheet("font-size: 11px;")

        layout.addWidget(self.stack, 1)
        layout.addWidget(self.file_drawer)
        layout.addWidget(self.legend_bar)
        layout.addWidget(hint_label)

        self.col_header.sectionClicked.connect(self._on_col_header_clicked)
        self.row_header.sectionClicked.connect(self._on_row_header_clicked)
        self.file_drawer.selection_modified.connect(self._on_drawer_selection_modified)
        self.toggle_shortcut = QShortcut(QKeySequence(Qt.Key_Space), self.table)
        self.toggle_shortcut.setContext(Qt.WidgetShortcut)
        self.toggle_shortcut.activated.connect(self.toggle_current_selection)

    @staticmethod
    def _make_legend_chip(text: str, bg: str, fg: str, *, dashed: bool = False) -> QLabel:
        label = QLabel(text)
        border = "1px dashed #4A5058" if dashed else "1px solid #3A3F46"
        label.setStyleSheet(
            f"background: {bg}; color: {fg}; border: {border}; "
            "border-radius: 4px; padding: 1px 6px; font-size: 11px;"
        )
        return label

    def populate(
        self,
        actions: list[ActionDiffItem],
        *,
        direction_of: Callable[[ActionDiffItem], str],
        status_filter: str,
        search_text: str,
        current_action_path: str = "",
    ) -> None:
        self._actions = list(actions)
        self._direction_of = direction_of
        self._status_filter = status_filter
        self._search_text = search_text.casefold().strip()
        self._current_action_path = current_action_path
        self._rebuild_grid()

    def set_filter(self, status_filter: str, search_text: str) -> None:
        normalized_search = search_text.casefold().strip()
        if self._status_filter == status_filter and self._search_text == normalized_search:
            return
        self._status_filter = status_filter
        self._search_text = normalized_search
        self._rebuild_grid()

    def set_current_action(self, relative_path: str, *, scroll: bool = False) -> None:
        self._current_action_path = relative_path
        target = relative_path.casefold()
        for path_key, widget in self._cells_by_path.items():
            is_target = bool(target) and path_key == target
            widget.set_current(is_target)
            if scroll and is_target:
                for (action_name, direction), cell in self._cell_widgets.items():
                    if cell is widget:
                        row_idx = self._rows.index(action_name)
                        col_idx = self._directions.index(direction)
                        self.table.scrollTo(
                            self.table.model().index(row_idx, col_idx),
                            QAbstractItemView.EnsureVisible,
                        )
                        break

    def sync_selection(self) -> None:
        for (action_name, direction), widget in self._cell_widgets.items():
            action = widget.action_item
            if action is None or not widget.matches_filter:
                continue
            state = self._selection.state_of(item.relative_path for item in action.transferable_files)
            widget.set_check_state(state)
        self._sync_headers()
        self.file_drawer.sync_selection()

    def set_controls_enabled(self, enabled: bool) -> None:
        self.table.setEnabled(enabled)
        self.col_header.setEnabled(enabled)
        self.row_header.setEnabled(enabled)
        self.file_drawer.setEnabled(enabled)

    def reset(self) -> None:
        self._actions = []
        self._current_action_path = ""
        self._rows = []
        self._directions = []
        self._cell_lookup.clear()
        self._visible_cells.clear()
        self._cells_by_path.clear()
        self._cell_widgets.clear()
        self.table.clearContents()
        self.table.setRowCount(0)
        self.table.setColumnCount(0)
        self.col_header.clear_states()
        self.row_header.clear_states()
        self.file_drawer.close_drawer()
        self.empty_label.setText("尚未扫描目录")
        self.stack.setCurrentWidget(self.empty_label)

    def row_names(self) -> list[str]:
        return list(self._rows)

    def column_directions(self) -> list[str]:
        return list(self._directions)

    def cell_widget(self, action_name: str, direction: str) -> _MatrixCellWidget | None:
        return self._cell_widgets.get((action_name, direction))

    def row_check_state(self, action_name: str) -> str:
        paths = self._row_transferable_paths(action_name)
        return self._selection.state_of(paths) if paths else NONE

    def column_check_state(self, direction: str) -> str:
        paths = self._column_transferable_paths(direction)
        return self._selection.state_of(paths) if paths else NONE

    def toggle_row(self, action_name: str) -> None:
        paths = self._row_transferable_paths(action_name)
        if not paths:
            return
        self._selection.toggle(paths)
        self.sync_selection()
        self.selection_modified.emit()

    def toggle_column(self, direction: str) -> None:
        paths = self._column_transferable_paths(direction)
        if not paths:
            return
        self._selection.toggle(paths)
        self.sync_selection()
        self.selection_modified.emit()

    def toggle_current_selection(self) -> None:
        if not self._current_action_path:
            return
        cell = self._cells_by_path.get(self._current_action_path.casefold())
        if cell is None or not cell.matches_filter or cell.action_item is None:
            return
        paths = {item.relative_path for item in cell.action_item.transferable_files}
        if not paths:
            return
        self._selection.toggle(paths)
        self.sync_selection()
        self.selection_modified.emit()

    def visible_action_count(self) -> int:
        return sum(1 for matched in self._visible_cells.values() if matched)

    def visible_transferable_paths(self) -> set[str]:
        paths: set[str] = set()
        for key, matched in self._visible_cells.items():
            if not matched:
                continue
            action = self._cell_lookup.get(key)
            if action is not None:
                paths.update(item.relative_path for item in action.transferable_files)
        return paths

    def open_file_drawer(self, relative_path: str) -> None:
        action = self._find_action_by_path(relative_path)
        if action is None:
            return
        if self.file_drawer.isVisible() and self.file_drawer.current_action_path.casefold() == relative_path.casefold():
            self.file_drawer.close_drawer()
            return
        self.file_drawer.open_action(action, self._direction_of(action))

    def close_file_drawer(self) -> None:
        self.file_drawer.close_drawer()

    def _matches_current_filter(self, action: ActionDiffItem) -> bool:
        if self._search_text:
            searchable = f"{action.action_name} {action.relative_path}".casefold()
            if self._search_text not in searchable:
                return False
        if self._status_filter == "all":
            return True
        if self._status_filter == "transfer":
            return action.transfer_file_count > 0 and action.status in {"only_left", "different"}
        return action.status == self._status_filter

    def _rebuild_grid(self) -> None:
        self._cell_lookup.clear()
        self._visible_cells.clear()
        self._cells_by_path.clear()
        self._cell_widgets.clear()
        self.table.clearContents()
        self.col_header.clear_states()
        self.row_header.clear_states()

        if not self._actions:
            self._rows = []
            self._directions = []
            self.table.setRowCount(0)
            self.table.setColumnCount(0)
            self.file_drawer.close_drawer()
            self.empty_label.setText("尚未扫描目录")
            self.stack.setCurrentWidget(self.empty_label)
            return

        # 收集每个格子的动作和筛选可见性
        matching_rows: set[str] = set()
        for action in self._actions:
            direction = self._direction_of(action)
            key = (action.action_name, direction)
            self._cell_lookup[key] = action
            matched = self._matches_current_filter(action)
            self._visible_cells[key] = matched
            if matched:
                matching_rows.add(action.action_name)

        if not matching_rows:
            self._rows = []
            self._directions = []
            self.table.setRowCount(0)
            self.table.setColumnCount(0)
            self.file_drawer.close_drawer()
            filter_label = self._filter_labels.get(self._status_filter, self._status_filter)
            self.empty_label.setText(f"当前「{filter_label}」筛选条件下没有匹配的动作")
            self.stack.setCurrentWidget(self.empty_label)
            return

        # 只展示在当前可见行里出现过的朝向列，保证空白组合最少
        visible_directions = {
            direction
            for (action_name, direction) in self._cell_lookup
            if action_name in matching_rows and direction
        }
        self._rows = sorted(matching_rows, key=_natural_sort_key)
        self._directions = sorted(visible_directions, key=lambda d: d.casefold())

        self.table.setRowCount(len(self._rows))
        self.table.setColumnCount(len(self._directions))
        self.table.setVerticalHeaderLabels(self._rows)
        self.table.setHorizontalHeaderLabels(self._directions)

        filter_label = self._filter_labels.get(self._status_filter, self._status_filter)
        current_key = self._current_action_path.casefold()

        for row_idx, action_name in enumerate(self._rows):
            self.table.setRowHeight(row_idx, 36)
            for col_idx, direction in enumerate(self._directions):
                key = (action_name, direction)
                action = self._cell_lookup.get(key)
                matched = self._visible_cells.get(key, False)
                cell = _MatrixCellWidget(
                    action,
                    direction=direction,
                    matches_filter=matched,
                    current_filter_label=filter_label,
                    parent=self.table,
                )
                cell.clicked.connect(self._on_cell_clicked)
                cell.double_clicked.connect(self._on_cell_double_clicked)
                cell.check_toggled.connect(self._on_cell_check_toggled)
                self.table.setCellWidget(row_idx, col_idx, cell)
                self._cell_widgets[key] = cell
                if action is not None and matched:
                    self._cells_by_path[action.relative_path.casefold()] = cell
                    if current_key and action.relative_path.casefold() == current_key:
                        cell.set_current(True)

        # 如果底部文件明细抽屉打开的动作已被过滤掉，顺便收起，避免状态错乱
        drawer_path = self.file_drawer.current_action_path.casefold()
        if drawer_path and drawer_path not in self._cells_by_path:
            self.file_drawer.close_drawer()

        self.sync_selection()
        self._fit_row_header_width()
        self.stack.setCurrentWidget(self.table)
        self._fit_column_widths()

    def resizeEvent(self, event) -> None:  # type: ignore[override]
        super().resizeEvent(event)
        if self._directions:
            self._fit_column_widths()

    def _fit_row_header_width(self) -> None:
        bold_font = QFont(self.row_header.font())
        bold_font.setBold(True)
        metrics = QFontMetrics(bold_font)
        max_text_w = max((metrics.horizontalAdvance(name) for name in self._rows), default=40)
        wanted = max(84, min(180, 7 + 13 + 6 + max_text_w + 14))
        self.row_header.setFixedWidth(wanted)

    def _fit_column_widths(self) -> None:
        col_count = len(self._directions)
        if col_count == 0:
            return
        bold_font = QFont(self.col_header.font())
        bold_font.setBold(True)
        header_metrics = QFontMetrics(bold_font)
        min_widths: list[int] = []
        for direction in self._directions:
            header_w = 7 + 13 + 6 + header_metrics.horizontalAdvance(direction) + 12
            cell_w = 0
            for action_name in self._rows:
                cell = self._cell_widgets.get((action_name, direction))
                if cell is not None:
                    cell_w = max(cell_w, cell.sizeHint().width() + 6)
            min_widths.append(max(82, header_w, cell_w))

        available = max(0, self.table.viewport().width() - 2)
        total_min = sum(min_widths)
        if available > total_min:
            extra_per_col = (available - total_min) // col_count
            for col_idx, base_w in enumerate(min_widths):
                self.table.setColumnWidth(col_idx, min(112, base_w + extra_per_col))
        else:
            for col_idx, base_w in enumerate(min_widths):
                self.table.setColumnWidth(col_idx, base_w)

    def _row_transferable_paths(self, action_name: str) -> set[str]:
        paths: set[str] = set()
        for direction in self._directions:
            key = (action_name, direction)
            if not self._visible_cells.get(key):
                continue
            action = self._cell_lookup.get(key)
            if action is not None:
                paths.update(item.relative_path for item in action.transferable_files)
        return paths

    def _column_transferable_paths(self, direction: str) -> set[str]:
        paths: set[str] = set()
        for action_name in self._rows:
            key = (action_name, direction)
            if not self._visible_cells.get(key):
                continue
            action = self._cell_lookup.get(key)
            if action is not None:
                paths.update(item.relative_path for item in action.transferable_files)
        return paths

    def _sync_headers(self) -> None:
        for row_idx, action_name in enumerate(self._rows):
            paths = self._row_transferable_paths(action_name)
            enabled = bool(paths)
            state = self._selection.state_of(paths) if enabled else NONE
            self.row_header.set_section_state(row_idx, state, enabled)
        for col_idx, direction in enumerate(self._directions):
            paths = self._column_transferable_paths(direction)
            enabled = bool(paths)
            state = self._selection.state_of(paths) if enabled else NONE
            self.col_header.set_section_state(col_idx, state, enabled)

    def _find_action_by_path(self, relative_path: str) -> ActionDiffItem | None:
        target = relative_path.casefold()
        for action in self._actions:
            if action.relative_path.casefold() == target:
                return action
        return None

    def _on_row_header_clicked(self, logical_index: int) -> None:
        if 0 <= logical_index < len(self._rows):
            self.toggle_row(self._rows[logical_index])

    def _on_col_header_clicked(self, logical_index: int) -> None:
        if 0 <= logical_index < len(self._directions):
            self.toggle_column(self._directions[logical_index])

    def _on_cell_clicked(self, relative_path: str) -> None:
        self.set_current_action(relative_path)
        self.action_selected.emit(relative_path)

    def _on_cell_double_clicked(self, relative_path: str) -> None:
        self.set_current_action(relative_path)
        self.open_file_drawer(relative_path)

    def _on_cell_check_toggled(self, relative_path: str, checked: bool) -> None:
        action = self._find_action_by_path(relative_path)
        if action is None:
            return
        paths = {item.relative_path for item in action.transferable_files}
        if not paths:
            return
        if checked:
            self._selection.add(paths)
        else:
            self._selection.remove(paths)
        self.sync_selection()
        self.selection_modified.emit()

    def _on_drawer_selection_modified(self) -> None:
        self.sync_selection()
        self.selection_modified.emit()
