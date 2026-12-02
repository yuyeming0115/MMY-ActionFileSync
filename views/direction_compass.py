from __future__ import annotations

from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QGridLayout, QPushButton, QSizePolicy, QVBoxLayout, QWidget

# 罗盘固定槽位：四角 + 四边中点，中央留空给角色精灵；对齐方式让按钮文字贴画布外缘。
COMPASS_SLOTS: tuple[tuple[int, int, str, Qt.Alignment], ...] = (
    (0, 0, "NW", Qt.AlignLeft | Qt.AlignTop),
    (0, 1, "N", Qt.AlignTop | Qt.AlignHCenter),
    (0, 2, "NE", Qt.AlignRight | Qt.AlignTop),
    (1, 0, "W", Qt.AlignLeft | Qt.AlignVCenter),
    (1, 2, "E", Qt.AlignRight | Qt.AlignVCenter),
    (2, 0, "SW", Qt.AlignLeft | Qt.AlignBottom),
    (2, 1, "S", Qt.AlignBottom | Qt.AlignHCenter),
    (2, 2, "SE", Qt.AlignRight | Qt.AlignBottom),
)

# 变更圆点颜色与清单状态色保持一致：新增待传=绿、内容变更=橙。
CHANGE_DOT_COLORS = {"only_left": "#4caf50", "different": "#e0a040"}


class CompassButton(QPushButton):
    """罗盘方向按钮；可在右上角叠加变更状态圆点。"""

    def __init__(self, direction: str) -> None:
        super().__init__(direction)
        self.setProperty("compassButton", True)
        self.setCheckable(True)
        self.setFocusPolicy(Qt.NoFocus)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self._change_color: str | None = None

    @property
    def change_color(self) -> str | None:
        return self._change_color

    def set_change_color(self, color: str | None) -> None:
        if color != self._change_color:
            self._change_color = color
            self.update()

    def paintEvent(self, event) -> None:  # type: ignore[override]
        super().paintEvent(event)
        if not self._change_color:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        # 选中态为金色底，圆点加深色描边保证可见
        painter.setPen(QPen(QColor("#1E2023"), 1) if self.isChecked() else Qt.NoPen)
        painter.setBrush(QColor(self._change_color))
        painter.drawEllipse(QPointF(self.width() - 5.0, 5.0), 2.5, 2.5)


class _CompassCell(QWidget):
    """九宫格里的一个朝向热区：把点击范围扩大到整格，文字按钮仍在原边缘位置。"""

    def __init__(self, button: CompassButton, alignment: Qt.Alignment, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.button = button
        self._hovered = False
        self._pressed = False
        # 用 ID 选择器把透明底色限定在格子自身，避免覆盖子控件 CompassButton 的金色样式
        self.setObjectName("compassCell")
        self.setStyleSheet("#compassCell { background: transparent; }")
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(0)
        layout.addWidget(button, 0, alignment)

    def _can_trigger(self) -> bool:
        return (not self.button.isHidden()) and self.button.isEnabled()

    def sync_state(self) -> None:
        """同步格子的悬停光标与提示文案；方向不可用或隐藏时恢复穿透。"""
        if self._can_trigger():
            self.setCursor(Qt.PointingHandCursor)
            self.setToolTip(self.button.toolTip())
        else:
            self._hovered = False
            self._pressed = False
            self.unsetCursor()
            self.setToolTip(self.button.toolTip() if not self.button.isHidden() else "")
        self.update()

    def enterEvent(self, event) -> None:  # type: ignore[override]
        if self._can_trigger():
            self._hovered = True
            self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # type: ignore[override]
        if self._hovered or self._pressed:
            self._hovered = False
            self._pressed = False
            self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # type: ignore[override]
        if event.button() == Qt.LeftButton and self._can_trigger():
            self._pressed = True
            event.accept()
            return
        event.ignore()

    def mouseReleaseEvent(self, event) -> None:  # type: ignore[override]
        if self._pressed and event.button() == Qt.LeftButton:
            self._pressed = False
            if self._can_trigger() and self.rect().contains(event.position().toPoint()):
                self.button.click()
            event.accept()
            return
        event.ignore()

    def paintEvent(self, event) -> None:  # type: ignore[override]
        # 平常完全透明不遮挡角色；只有鼠标移入可用格子时才画极淡的金色热区提示
        if self._hovered and self._can_trigger():
            painter = QPainter(self)
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setPen(QPen(QColor(212, 175, 55, 70), 1))
            painter.setBrush(QColor(212, 175, 55, 24))
            painter.drawRoundedRect(self.rect().adjusted(2, 2, -2, -2), 6, 6)
        super().paintEvent(event)


class DirectionCompass(QWidget):
    """预览画布上的八方向罗盘覆盖层（九宫格均分点击区域）。

    覆盖层自身对鼠标透明（不挡画布拖放），周围 8 个格子把点击热区扩大到
    各自对应的 1/3 × 1/3 区域，中间格子留给画布拖放与角色展示；
    点击只发出意图信号，跳转与预览刷新由左侧清单驱动（清单是唯一真相源）。
    """

    direction_clicked = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        # 注意：绝不能在此设 WA_TransparentForMouseEvents——Qt 命中测试会跳过该属性
        # 控件的整棵子树，8 个方向按钮将收不到任何真实鼠标点击（程序化 .click() 不受
        # 影响，因此单元测试测不出来）。空白区域的鼠标事件由 QWidget 默认 ignore()
        # 冒泡回画布，按钮/空白处拖放目标也都会沿父链找到 acceptDrops 的画布。
        #
        # 透明背景只作用于罗盘这一层本身（用对象名 + ID 选择器 #directionCompass 限定）。
        # 以前写的是不带选择器的 "background:transparent;"，在 Qt 里它相当于 "* { ... }"，
        # 会连带作用到下面 8 个方向按钮；而且它离按钮更近，优先级比主窗口样式表还高，
        # 结果按钮「选中」时的金色底、「悬停」时的半透明金底都被盖成了透明：
        # 当前方向的文字变成深色，底色却没画出来，几乎看不见。
        # 按钮自己的透明底已在主窗口样式表 QPushButton[compassButton="true"] 里写明，不受影响。
        self.setObjectName("directionCompass")
        self.setStyleSheet("#directionCompass { background: transparent; }")
        self._user_visible = True
        self._context_valid = False

        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        for index in range(3):
            layout.setRowStretch(index, 1)
            layout.setColumnStretch(index, 1)

        self._buttons: dict[str, CompassButton] = {}
        self._cells: dict[str, _CompassCell] = {}
        for row, column, direction, alignment in COMPASS_SLOTS:
            button = CompassButton(direction)
            button.clicked.connect(
                lambda checked=False, b=button, d=direction: self.direction_clicked.emit(d) if b.isEnabled() else None
            )
            cell = _CompassCell(button, alignment)
            layout.addWidget(cell, row, column)
            self._buttons[direction] = button
            self._cells[direction] = cell
        center = QWidget()
        center.setObjectName("compassCenter")
        center.setStyleSheet("#compassCenter { background: transparent; }")
        center.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        layout.addWidget(center, 1, 1)
        self.hide()

    @property
    def user_visible(self) -> bool:
        return self._user_visible

    def button_for(self, direction: str) -> CompassButton | None:
        return self._buttons.get(direction.upper())

    def cell_for(self, direction: str) -> _CompassCell | None:
        return self._cells.get(direction.upper())

    def set_user_visible(self, visible: bool) -> None:
        """用户显示开关（持久化设置），与上下文有效性共同决定罗盘是否显示。"""
        if visible != self._user_visible:
            self._user_visible = visible
            self._update_visibility()

    def set_context(
        self,
        current_direction: str,
        action_name: str,
        direction_status: dict[str, str],
        known_directions: set[str] | None = None,
    ) -> None:
        """同步罗盘状态（方向匹配一律 casefold，兼容目录大小写差异）。

        Args:
            current_direction: 当前预览方向（relative_path 一级父目录，可为空）。
            action_name: 当前动作名。
            direction_status: 数据中存在同名动作的方向 -> 动作状态（大小写以目录为准）。
            known_directions: 整个清单中出现过的方向集合；槽位不在其中则隐藏，
                数据集不含的方向不占位（如纯四方向数据只显示 4 个槽位）。
        """
        current_fold = current_direction.casefold()
        known_fold = {d.casefold() for d in (known_directions if known_directions is not None else direction_status)}
        status_by_fold = {d.casefold(): s for d, s in direction_status.items()}
        name_by_fold = {d.casefold(): d for d in direction_status}
        for slot, button in self._buttons.items():
            fold = slot.casefold()
            cell = self._cells[slot]
            if fold not in known_fold:
                button.hide()
                cell.sync_state()
                continue
            status = status_by_fold.get(fold)
            available = status is not None
            button.show()
            button.setEnabled(available)
            button.setChecked(available and fold == current_fold)
            button.set_change_color(CHANGE_DOT_COLORS.get(status) if available else None)
            if available:
                button.setToolTip(f"预览 {name_by_fold[fold]}/{action_name}")
            else:
                button.setToolTip(f"{slot} 朝向下没有同名动作「{action_name}」")
            cell.sync_state()
        self._context_valid = bool(current_direction and action_name and direction_status)
        self._update_visibility()

    def _update_visibility(self) -> None:
        self.setVisible(self._user_visible and self._context_valid)
