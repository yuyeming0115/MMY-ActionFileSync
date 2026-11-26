"""表格列宽小工具：按内容自动加宽列、表头右键菜单。

动作清单和传输确认窗口都用到，所以单独放在这里，避免两处各写一份。
"""

from __future__ import annotations

from typing import Callable, Iterable

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import QHeaderView, QMenu, QTreeView

# 鼠标停在表头上时显示的提示
HEADER_TIP = "拖动表头上两列之间的分隔线可以调整列宽；双击分隔线自动适应内容；右键表头有更多选项"

# 文字左右的留白（表头样式里 padding 是 7px，再留一点余量）
_PADDING = 24
# 自动加宽的上限，防止一个特别长的名字把列撑得太宽
_MAX_AUTO_WIDTH = 360


def widen_to_fit(view: QTreeView, column: int, texts: Iterable[tuple[str, bool]]) -> None:
    """如果某列太窄、文字显示不全，就把它加宽到刚好放得下；本来够宽就不动。

    Args:
        view: 表格（QTreeView 或 QTreeWidget）。
        column: 第几列（从 0 开始数）。
        texts: 这一列里每一格的 (文字, 是否加粗)。加粗的字更宽，要分开量。
    """
    base = QFont(view.font())
    bold = QFont(base)
    bold.setBold(True)
    # QFontMetrics 用来量「一段文字用某种字体显示有多宽」；只建两个，反复用，速度快
    metrics = {False: QFontMetrics(base), True: QFontMetrics(bold)}
    # 至少要放得下表头文字本身
    needed = view.header().sectionSizeHint(column)
    for text, is_bold in texts:
        if text:
            needed = max(needed, metrics[bool(is_bold)].horizontalAdvance(text) + _PADDING)
    needed = min(needed, _MAX_AUTO_WIDTH)
    if view.columnWidth(column) < needed:
        view.setColumnWidth(column, needed)


def install_header_menu(header: QHeaderView, actions: list[tuple[str, Callable[[], None]]]) -> None:
    """给表头加上悬停提示和右键菜单。

    Args:
        header: 表格的表头（view.header()）。
        actions: 菜单项列表，每项是 (显示文字, 点击后要执行的函数)。
    """
    header.setToolTip(HEADER_TIP)
    # CustomContextMenu：右键时不弹系统默认菜单，而是发出信号，由下面的 show_menu 来弹
    header.setContextMenuPolicy(Qt.CustomContextMenu)

    def show_menu(pos) -> None:
        menu = QMenu(header)
        for text, callback in actions:
            menu.addAction(text, callback)
        try:
            menu.exec(header.mapToGlobal(pos))  # 在鼠标位置弹出菜单
        finally:
            menu.deleteLater()

    header.customContextMenuRequested.connect(show_menu)
