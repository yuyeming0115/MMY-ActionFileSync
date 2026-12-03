from __future__ import annotations

from pathlib import Path, PurePosixPath

from PySide6.QtCore import QSortFilterProxyModel, Qt, Signal
from PySide6.QtGui import QColor, QFont, QKeySequence, QShortcut, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QStackedWidget,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from models.action_diff import ActionDiffItem, FileDiffItem
from models.selection_store import ALL, PARTIAL, SelectionStore
from views.action_matrix_view import ActionMatrixView
from views.column_tools import install_header_menu, widen_to_fit
from views.flow_layout import ButtonRowArea, FlowLayout


ROLE_KIND = Qt.UserRole + 1
ROLE_OBJECT = Qt.UserRole + 2
ROLE_STATUS = Qt.UserRole + 3
ROLE_SEARCH = Qt.UserRole + 4
ROLE_TRANSFERABLE = Qt.UserRole + 5

STATUS_LABELS = {
    "only_left": "新增待传",
    "different": "内容变更",
    "same": "已一致",
    "only_right": "仅 SVN 有",
    "conflict": "重名冲突",
    "unknown": "无法判断",
}

STATUS_FOREGROUND = {
    "only_left": QColor("#4caf50"),
    "different": QColor("#e0a040"),
    "same": QColor("#4caf50"),
    "only_right": QColor("#b985d9"),
    "conflict": QColor("#ff6b5e"),
    "unknown": QColor("#96A1AD"),
}

EXTRA_TO_TARGET_FOREGROUND = QColor("#ff6b5e")
DIMENSION_MISMATCH_FOREGROUND = QColor("#ff9800")

# 常见的角色朝向文件夹名（统一小写比较）。清单里所有动作都在这些文件夹下时，
# 第二列标题显示「朝向」；否则（多层目录、图集等）显示「目录」。
_DIRECTION_NAMES = {"e", "n", "ne", "nw", "s", "se", "sw", "w"}

# 「变化」列表头的悬停说明：用大白话解释 +N / ~N / -N
CHANGE_LEGEND = (
    "变化列符号说明：\n"
    "+N　来源新增 N 个文件，SVN 里还没有\n"
    "~N　N 个文件内容有变化，传输会覆盖 SVN 里的旧文件\n"
    "-N　N 个文件只在 SVN 里有，不会被删除"
)

ACTION_HIGHLIGHT_STATUSES = ("only_left", "different")

# 动作快捷按钮数量上限。图集条目的 action_name 是完整文件名，
# 若不限制会按文件名去重出几千个按钮，导致界面卡死。
_MAX_ACTION_BUTTONS = 24


class ActionFilterProxyModel(QSortFilterProxyModel):
    def __init__(self) -> None:
        super().__init__()
        self.status_filter = "transfer"
        self.search_text = ""
        self.setRecursiveFilteringEnabled(True)

    def set_status_filter(self, value: str) -> None:
        self.status_filter = value
        self.refresh_filter()

    def set_search_text(self, value: str) -> None:
        self.search_text = value.casefold().strip()
        self.refresh_filter()

    def refresh_filter(self) -> None:
        if hasattr(self, "beginFilterChange") and hasattr(self, "endFilterChange"):
            self.beginFilterChange()
            self.endFilterChange(QSortFilterProxyModel.Direction.Rows)
        else:
            self.invalidateFilter()

    def filterAcceptsRow(self, source_row, source_parent) -> bool:  # type: ignore[override]
        model = self.sourceModel()
        index = model.index(source_row, 0, source_parent)
        if source_parent.isValid():
            # 子文件行继承父动作的过滤条件；占位行不能无条件放行，
            # 否则递归过滤会用它“救回”被状态过滤隐藏的父行（过滤失效）。
            parent = source_parent.siblingAtColumn(0)
            status = parent.data(ROLE_STATUS)
            searchable = str(parent.data(ROLE_SEARCH) or "").casefold()
            transferable = bool(parent.data(ROLE_TRANSFERABLE))
        else:
            status = index.data(ROLE_STATUS)
            searchable = str(index.data(ROLE_SEARCH) or "").casefold()
            transferable = bool(index.data(ROLE_TRANSFERABLE))
        if self.search_text and self.search_text not in searchable:
            return False
        if self.status_filter == "all":
            return True
        if self.status_filter == "transfer":
            return transferable and status in {"only_left", "different"}
        return status == self.status_filter


class ActionDiffPanel(QWidget):
    action_selected = Signal(str)
    selection_changed = Signal(object)
    jump_filter_relaxed = Signal(str)
    conflict_target_selected = Signal(str, str)

    def __init__(self) -> None:
        super().__init__()
        self.actions: list[ActionDiffItem] = []
        # 勾选状态仓库：勾了哪些文件只存在这里一份，控制器的 AppState 用的也是同一个对象
        self.selection = SelectionStore()
        self._updating_checks = False
        # 当前高亮（预览中）的动作路径，重新扫描后用于保持选中行不跳回第一行
        self._current_action_path = ""
        # 本次是否因「待更新为空」自动放宽到了「全部」过滤
        self._auto_relaxed = False
        self._ui_mode = False
        # 用户手动指定的显示视图（None = 按数据结构自动选择，朝向/动作结构优先用矩阵）
        self._user_view_mode: str | None = None
        self.filter_buttons: dict[str, QPushButton] = {}
        self.view_mode_buttons: dict[str, QPushButton] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        title_row = QHBoxLayout()
        title_row.setSpacing(6)
        self.title_label = QLabel("动作差异清单")
        self.title_label.setProperty("sectionTitle", True)
        self.view_mode_group = QButtonGroup(self)
        self.view_mode_group.setExclusive(True)
        for label, mode in [("矩阵", "matrix"), ("列表", "list")]:
            mode_button = QPushButton(label)
            mode_button.setCheckable(True)
            mode_button.setProperty("viewModeTab", True)
            mode_button.setProperty("viewMode", mode)
            mode_button.setVisible(False)
            self.view_mode_group.addButton(mode_button)
            self.view_mode_buttons[mode] = mode_button
        self.visible_label = QLabel("尚未扫描")
        self.visible_label.setProperty("secondaryText", True)
        title_row.addWidget(self.title_label)
        title_row.addWidget(self.view_mode_buttons["matrix"])
        title_row.addWidget(self.view_mode_buttons["list"])
        title_row.addStretch(1)
        title_row.addWidget(self.visible_label)

        self.filter_group = QButtonGroup(self)
        self.filter_group.setExclusive(True)
        self.filter_bar = ButtonRowArea("状态筛选", max_lines=3, spacing=4, min_line_padding=6)
        filter_flow = self.filter_bar.flow()
        self.filter_hint_label = QLabel("只影响显示:")
        self.filter_hint_label.setProperty("secondaryText", True)
        self.filter_hint_label.setStyleSheet("font-size: 11px;")
        filter_flow.addWidget(self.filter_hint_label)
        for label, value in [
            ("待更新", "transfer"),
            ("新增", "only_left"),
            ("内容变更", "different"),
            ("冲突", "conflict"),
            ("已一致", "same"),
            # 仅 SVN 有：只在 SVN（目标）里有、来源里没有的动作。
            # 以前缺这个按钮，各项数字加起来对不上「全部」。这类动作不会被传输，只是能看到。
            ("仅 SVN 有", "only_right"),
            # 无法判断：缺少足够信息的动作。平时为 0，出现时才显示按钮。
            ("无法判断", "unknown"),
            ("全部", "all"),
        ]:
            button = QPushButton(label)
            button.setCheckable(True)
            button.setProperty("filterPill", True)
            button.setProperty("filterValue", value)
            button.setProperty("baseLabel", label)
            button.setToolTip("只改变当前显示过滤，不会改动已勾选的传输范围")
            if value == "transfer":
                button.setChecked(True)
            # 这两个按钮默认先藏起来，是否显示由 _sync_conflict_filter_visibility 按数据决定
            if value in {"conflict", "unknown"}:
                button.setVisible(False)
            self.filter_group.addButton(button)
            self.filter_buttons[value] = button
            filter_flow.addWidget(button)
        self.filter_bar.sync_height()

        search_row = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索动作或相对路径")
        self.select_visible_button = QPushButton("全选当前结果")
        self.select_changed_button = QPushButton("仅勾选有变更")
        self.select_changed_button.setToolTip("只勾选所有有变更动作的文件，替换当前选择")
        # 「清空选择」只保留底部挨着「传输预览并开始」的那一个，这里不再重复放
        search_row.addWidget(self.search_edit, 1)
        search_row.addWidget(self.select_visible_button)
        search_row.addWidget(self.select_changed_button)

        self.direction_buttons_row, self.direction_buttons_layout = self._make_button_row("朝向快捷选择")
        self.direction_buttons_row.hide()
        self.action_buttons_row, self.action_buttons_layout = self._make_button_row("动作快捷选择")

        self.model = QStandardItemModel(self)
        # 先建好 7 列（表头文字只是占位），下面创建完视图后会由 _apply_headers 改成正式文字，
        # 并隐藏第 1 列复制箭头列
        self.model.setHorizontalHeaderLabels(["选择", "方向", "目录", "动作", "状态", "变化", "大小"])
        self.proxy = ActionFilterProxyModel()
        self.proxy.setSourceModel(self.model)
        self.view = QTreeView()
        self.view.setModel(self.proxy)
        self.view.setRootIsDecorated(True)
        self.view.setUniformRowHeights(True)
        self.view.setAlternatingRowColors(True)
        self.view.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.view.setToolTip("单击行切换预览；按空格切换勾选；Ctrl/Shift 多选后批量勾选")
        self.view.setIndentation(16)
        self.view.setExpandsOnDoubleClick(False)
        header = self.view.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Interactive)
        # 动作/文件列也设为 Interactive，避免 Stretch 导致自己不能拖、拖右侧列时反向挤压动作列
        header.setSectionResizeMode(3, QHeaderView.Interactive)
        # 状态 / 变化 / 大小：以前是「按内容自动宽度」，用户拖不动。
        # 现在改成可以拖（Interactive），扫描完后再按内容自动加宽一次（见 _fit_text_columns）
        header.setSectionResizeMode(4, QHeaderView.Interactive)
        header.setSectionResizeMode(5, QHeaderView.Interactive)
        header.setSectionResizeMode(6, QHeaderView.Interactive)
        # 表头右键菜单：一键按内容调整列宽
        install_header_menu(header, [("自动调整列宽", self._fit_text_columns)])
        self.view.setColumnWidth(2, 80)
        self.view.setColumnWidth(3, 130)
        self.view.setColumnWidth(4, 82)
        self.view.setColumnWidth(5, 72)
        self.view.setColumnWidth(6, 86)
        # 按当前模式设置表头文字，并隐藏复制箭头列（见 _apply_headers）
        self._apply_headers()

        self.matrix_view = ActionMatrixView(self.selection, self)
        self.list_page = QWidget()
        list_layout = QVBoxLayout(self.list_page)
        list_layout.setContentsMargins(0, 0, 0, 0)
        list_layout.setSpacing(6)
        list_layout.addWidget(self.direction_buttons_row)
        list_layout.addWidget(self.action_buttons_row)
        list_layout.addWidget(self.view, 1)

        # 默认把树形列表页放到后面；遇到「朝向/动作」结构时自动切到动作×朝向矩阵页
        self.content_stack = QStackedWidget()
        self.content_stack.addWidget(self.matrix_view)
        self.content_stack.addWidget(self.list_page)
        self.content_stack.setCurrentWidget(self.list_page)

        layout.addLayout(title_row)
        layout.addWidget(self.filter_bar)
        layout.addLayout(search_row)
        layout.addWidget(self.content_stack, 1)

        self.view_mode_group.buttonClicked.connect(self._on_view_mode_clicked)
        self.matrix_view.action_selected.connect(self._on_matrix_action_selected)
        self.matrix_view.selection_modified.connect(self._refresh_selection_ui)
        self.filter_group.buttonClicked.connect(self._on_filter_changed)
        self.search_edit.textChanged.connect(self._on_search_changed)
        self.select_visible_button.clicked.connect(self.select_visible)
        self.select_changed_button.clicked.connect(self.select_changed)
        self.model.itemChanged.connect(self._on_item_changed)
        self.view.expanded.connect(self._on_expanded)
        self.view.selectionModel().currentChanged.connect(self._on_current_changed)
        self.view.clicked.connect(self._on_clicked)
        self.view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.view.customContextMenuRequested.connect(self._show_context_menu)
        self.toggle_selection_shortcut = QShortcut(QKeySequence(Qt.Key_Space), self.view)
        self.toggle_selection_shortcut.setContext(Qt.WidgetShortcut)
        self.toggle_selection_shortcut.activated.connect(self.toggle_highlighted)

    @property
    def selected_paths(self) -> set[str]:
        """当前勾选的文件（副本，只读）。要修改请用 set_selected_paths 或 self.selection 的方法。"""
        return self.selection.paths

    @property
    def view_mode(self) -> str:
        """当前展示模式：'matrix'（动作×朝向矩阵）或 'list'（树形列表）。"""
        return "matrix" if self.content_stack.currentWidget() is self.matrix_view else "list"

    def set_view_mode(self, mode: str) -> None:
        """在兼容矩阵的数据集上手动切换 'matrix' 与 'list' 视图。"""
        if mode not in {"matrix", "list"}:
            return
        self._user_view_mode = mode
        self._sync_view_mode()
        if self.view_mode == "matrix":
            self.matrix_view.set_current_action(self._current_action_path)
            self.matrix_view.sync_selection()

    def _on_view_mode_clicked(self, button: QPushButton) -> None:
        self.set_view_mode(str(button.property("viewMode") or "list"))

    def _can_use_matrix(self, actions: list[ActionDiffItem]) -> bool:
        """只有规范「朝向/动作」二级结构且无同名格冲突时才启用二维矩阵。"""
        if self._ui_mode or not actions:
            return False
        seen_pairs: set[tuple[str, str]] = set()
        for action in actions:
            node = action.source_node or action.target_node
            extra = getattr(node, "extra", None) or {}
            if extra.get("layout") in {"atlas", "ui"}:
                return False
            direction = self._direction_of(action)
            if not direction or direction.casefold() not in _DIRECTION_NAMES:
                return False
            pair = (action.action_name.casefold(), direction.casefold())
            if pair in seen_pairs:
                return False
            seen_pairs.add(pair)
        return True

    def _sync_view_mode(self) -> None:
        """根据数据形状和用户切换偏好同步矩阵/列表页、标题和右上角切换按钮。"""
        eligible = self._can_use_matrix(self.actions)
        if not eligible:
            target_mode = "list"
        elif self._user_view_mode in {"matrix", "list"}:
            target_mode = self._user_view_mode
        else:
            target_mode = "matrix"
        for mode_key, button in self.view_mode_buttons.items():
            button.setVisible(eligible)
            button.setChecked(mode_key == target_mode)
        self.content_stack.setCurrentWidget(
            self.matrix_view if target_mode == "matrix" else self.list_page
        )
        if self._ui_mode:
            self.title_label.setText("UI 资源差异清单")
        elif target_mode == "matrix":
            self.title_label.setText("动作差异矩阵")
        else:
            self.title_label.setText("动作差异清单")

    def set_ui_mode(self, enabled: bool) -> None:
        self._ui_mode = enabled
        self.search_edit.setPlaceholderText(
            "搜索文件名、来源路径或目标路径" if enabled else "搜索动作或相对路径"
        )
        self._apply_headers()
        if enabled:
            self._rebuild_direction_buttons()
            self._rebuild_action_buttons()
        self._sync_conflict_filter_visibility()
        self._sync_view_mode()
        self._update_visible_label()
        self.filter_bar.sync_height()

    def _sync_conflict_filter_visibility(self) -> None:
        """按需显示「冲突」「无法判断」这两个平时用不到的筛选按钮。"""
        # 冲突：UI 资源模式下一直显示；其他模式下只有出现冲突动作时才显示
        has_conflicts = any(action.status == "conflict" for action in self.actions)
        self._set_filter_button_visible("conflict", self._ui_mode or has_conflicts)
        # 无法判断：只有出现这种状态的动作时才显示，平时不占位置
        has_unknown = any(action.status == "unknown" for action in self.actions)
        self._set_filter_button_visible("unknown", has_unknown)
        self.filter_bar.sync_height()

    def _set_filter_button_visible(self, value: str, visible: bool) -> None:
        """显示或隐藏某个筛选按钮。

        如果要隐藏的按钮恰好是当前选中的筛选，就退回默认的「待更新」，
        否则清单会停在一个已经看不见的筛选上，用户不知道为什么列表变空了。
        """
        button = self.filter_buttons.get(value)
        if button is None:
            return
        button.setVisible(visible)
        if not visible and self.proxy.status_filter == value:
            self._apply_status_filter("transfer")

    def populate(self, actions: list[ActionDiffItem], selected_paths: set[str] | None = None) -> None:
        previous_path = self._current_action_path
        self.actions = actions
        # 先告诉勾选仓库「这次哪些文件可以勾」，再放入要保留的勾选（不能勾的会被自动去掉）
        self.selection.set_eligible(self._transferable_paths(actions))
        self.selection.replace(selected_paths or set())
        self._updating_checks = True
        try:
            self.model.removeRows(0, self.model.rowCount())
            for action in actions:
                self.model.appendRow(self._build_action_row(action))
        finally:
            self._updating_checks = False
        # 上一次是「无待更新」自动放宽到「全部」的，本次一旦出现待更新就切回默认过滤
        if self._auto_relaxed and any(action.transfer_file_count for action in actions):
            self._apply_status_filter("transfer")
        self.proxy.refresh_filter()
        self._relax_filter_when_empty()
        self._update_filter_counts()
        # 清单换了内容，第二列该叫「朝向」还是「目录」可能也变了
        self._apply_headers()
        # 文字放不下的列自动加宽（用户已经拖宽的列不会被缩回去）
        self._fit_text_columns()
        self._sync_view_mode()
        # 只有确实支持矩阵的结构（朝向/动作）才构建矩阵格子，避免上千条图集或 UI 列表多做无效初始化
        if self._can_use_matrix(actions):
            self.matrix_view.populate(
                actions,
                direction_of=self._direction_of,
                status_filter=self.proxy.status_filter,
                search_text=self.proxy.search_text,
                current_action_path=self._current_action_path,
            )
        else:
            self.matrix_view.reset()
        self._update_visible_label()
        self._restore_current(previous_path)
        self._rebuild_direction_buttons()
        self._rebuild_action_buttons()
        self._emit_selection()

    def reset(self) -> None:
        self.actions = []
        self.selection.set_eligible(set())  # 清单清空了，勾选也一起清空
        self._current_action_path = ""
        self._auto_relaxed = False
        self._user_view_mode = None
        self.model.removeRows(0, self.model.rowCount())
        self.search_edit.clear()
        self.visible_label.setText("尚未扫描")
        self._apply_headers()
        self.matrix_view.reset()
        self._sync_view_mode()
        self._rebuild_direction_buttons()
        self._rebuild_action_buttons()
        self._emit_selection()

    def _relax_filter_when_empty(self) -> None:
        """「待更新」为空但存在动作时，自动放宽到「全部」。

        两侧目录相同（或内容完全一致）时所有动作都是「已一致」，默认的
        「待更新」过滤会把清单清成 0 行 —— 没有行就没有当前动作，预览区
        自然看不到任何动画序列。这里只在「有动作却一行都看不见」时兜底
        放宽一次，并把过滤按钮同步为「全部」，用户仍可手动切回。
        """
        self._auto_relaxed = False
        if not self.actions:
            return
        if not self.proxy.rowCount() and self.proxy.status_filter != "all":
            self._apply_status_filter("all")
        # 只要处于「全部」且一个待更新动作都没有，就保留提示（刷新后依然成立）
        self._auto_relaxed = (
            self.proxy.status_filter == "all"
            and self.proxy.rowCount() > 0
            and not any(action.transfer_file_count for action in self.actions)
        )

    def _restore_current(self, previous_path: str) -> None:
        """重新扫描后尽量停在原动作上（保证预览跟着刷新），否则退回第一行。"""
        index = None
        if previous_path:
            row = next(
                (
                    position
                    for position, action in enumerate(self.actions)
                    if action.relative_path.casefold() == previous_path.casefold()
                ),
                None,
            )
            if row is not None:
                mapped = self.proxy.mapFromSource(self.model.index(row, 0))
                if mapped.isValid():
                    index = mapped
        if index is None:
            if not self.proxy.rowCount():
                return
            index = self.proxy.index(0, 0)
        selection = self.view.selectionModel()
        selection.blockSignals(True)
        try:
            self.view.setCurrentIndex(index)
        finally:
            selection.blockSignals(False)
        # 同一次扫描内 currentChanged 已被屏蔽，这里显式触发一次预览联动
        self._emit_action(index)

    def set_selected_paths(self, paths: set[str]) -> None:
        """把勾选整体换成 paths（不能传输的文件会被自动去掉），并刷新界面。"""
        self.selection.replace(paths)
        self._refresh_selection_ui()

    def _refresh_selection_ui(self) -> None:
        """勾选变了以后：刷新复选框、矩阵、朝向/动作快捷按钮，并通知控制器更新底部摘要。"""
        self._sync_all_checks()
        self.matrix_view.sync_selection()
        self._sync_direction_buttons()
        self._sync_action_buttons()
        self._emit_selection()

    @staticmethod
    def _transferable_paths(actions) -> set[str]:
        """这批动作里所有「可以传输」的文件路径，也就是可以勾选的范围。"""
        return {item.relative_path for action in actions for item in action.transferable_files}

    def all_directions(self) -> set[str]:
        """清单中出现过的方向目录集合（大小写以目录为准）。"""
        return {direction for direction in (self._direction_of(action) for action in self.actions) if direction}

    def directions_for(self, action_name: str) -> dict[str, str]:
        """包含同名动作的方向映射：方向 -> 动作状态（动作名 casefold 匹配）。"""
        target = action_name.casefold()
        result: dict[str, str] = {}
        for action in self.actions:
            if action.action_name.casefold() == target:
                direction = self._direction_of(action)
                if direction:
                    result[direction] = action.status
        return result

    def jump_to_action(self, relative_path: str) -> bool:
        """把清单当前行定位到指定动作并触发预览联动。

        目标行被状态过滤/搜索隐藏时自动放宽（过滤切到「全部」、必要时清空搜索），
        放宽动作通过 jump_filter_relaxed 通知外部记日志。返回是否成功定位。
        """
        target = relative_path.casefold()
        row = next(
            (index for index, action in enumerate(self.actions) if action.relative_path.casefold() == target),
            None,
        )
        if row is None:
            return False
        source_index = self.model.index(row, 0)
        proxy_index = self.proxy.mapFromSource(source_index)
        relaxed = False
        if not proxy_index.isValid() and self.proxy.status_filter != "all":
            self._apply_status_filter("all")
            relaxed = True
            proxy_index = self.proxy.mapFromSource(source_index)
        if not proxy_index.isValid() and self.search_edit.text():
            self.search_edit.clear()
            relaxed = True
            proxy_index = self.proxy.mapFromSource(source_index)
        if not proxy_index.isValid():
            return False
        if relaxed:
            self.jump_filter_relaxed.emit(relative_path)
        self.view.scrollTo(proxy_index, QAbstractItemView.EnsureVisible)
        self.view.setCurrentIndex(proxy_index)
        self.matrix_view.set_current_action(self.actions[row].relative_path, scroll=True)
        return True

    def _apply_status_filter(self, value: str) -> None:
        """以编程方式切换状态过滤，并同步过滤按钮的选中态与矩阵显示。"""
        self._auto_relaxed = False
        button = self.filter_buttons.get(value)
        if button is not None:
            button.setChecked(True)
        self.proxy.set_status_filter(value)
        self.matrix_view.set_filter(self.proxy.status_filter, self.proxy.search_text)
        self._update_visible_label()

    @staticmethod
    def _make_button_row(accessible_name: str) -> tuple[ButtonRowArea, FlowLayout]:
        """按钮行容器：按钮按可用宽度自动换行，不出现横向滚动条。"""
        row = ButtonRowArea(accessible_name)
        return row, row.flow()

    @staticmethod
    def _direction_of(action: ActionDiffItem) -> str:
        """取动作所属方向。

        传统序列帧动作取父目录名；图集条目的方向藏在文件名里，
        由扫描器解析后放在 ``source_node.extra['direction']``。
        """
        node = action.source_node or action.target_node
        extra = getattr(node, "extra", None) or {}
        direction = str(extra.get("direction") or "")
        if direction:
            return direction
        parent = PurePosixPath(action.relative_path).parent.as_posix()
        return "" if parent == "." else parent

    def _direction_button_paths(self, direction: str) -> set[str]:
        """收集该方向（一级目录）下所有动作的可传输文件相对路径。"""
        paths: set[str] = set()
        for action in self.actions:
            if self._direction_of(action) == direction:
                paths.update(item.relative_path for item in action.transferable_files)
        return paths

    def _rebuild_direction_buttons(self) -> None:
        """根据当前动作清单重建方向快捷按钮（按自然顺序去重，无方向时隐藏整行）。"""
        layout = self.direction_buttons_layout
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        if self._ui_mode:
            self.direction_buttons_row.setVisible(False)
            self.direction_buttons_row.sync_height()
            return
        directions = sorted(
            {direction for direction in (self._direction_of(action) for action in self.actions) if direction}
        )
        self.direction_buttons_row.setVisible(bool(directions))
        for direction in directions:
            button = QPushButton(direction)
            button.setCheckable(True)
            button.setProperty("directionButton", True)
            button.setToolTip(f"勾选 {direction} 下的所有动作")
            button.clicked.connect(
                lambda checked=False, d=direction: self._on_direction_button_toggled(d, checked)
            )
            layout.addWidget(button)
        self._sync_direction_buttons()
        self.direction_buttons_row.sync_height()

    def _sync_direction_buttons(self) -> None:
        """根据当前选中状态刷新各方向按钮的 checked 态（单次遍历）。"""
        totals: dict[str, int] = {}
        selected: dict[str, int] = {}
        for action in self.actions:
            direction = self._direction_of(action)
            if not direction:
                continue
            totals[direction] = totals.get(direction, 0) + action.transfer_file_count
            selected[direction] = selected.get(direction, 0) + sum(
                1 for item in action.transferable_files if self.selection.contains(item.relative_path)
            )
        for index in range(self.direction_buttons_layout.count()):
            button = self.direction_buttons_layout.itemAt(index).widget()
            if not isinstance(button, QPushButton):
                continue
            direction = button.text()
            total = totals.get(direction, 0)
            picked = selected.get(direction, 0)
            button.setChecked(total > 0 and picked >= total)

    def _on_direction_button_toggled(self, direction: str, checked: bool) -> None:
        """点击方向按钮：勾选/取消该方向下所有动作的可传输文件。"""
        paths = self._direction_button_paths(direction)
        if not paths:
            # 该方向没有可传输文件（如全部已一致）：勾选不生效，
            # 但 Qt 已翻转按钮视觉状态，需同步回真实选中状态（避免“空点亮起”）。
            self._sync_direction_buttons()
            return
        if checked:
            self.selection.add(paths)
        else:
            self.selection.remove(paths)
        self._refresh_selection_ui()

    def _action_button_paths(self, name: str) -> set[str]:
        """收集所有同名动作的可传输文件相对路径。"""
        paths: set[str] = set()
        for action in self.actions:
            if self._action_label(action) == name:
                paths.update(item.relative_path for item in action.transferable_files)
        return paths

    def _action_label(self, action: ActionDiffItem) -> str:
        """动作按钮的显示名：优先用图集解析出的动作名，避免按钮爆炸。"""
        node = action.source_node or action.target_node
        extra = getattr(node, "extra", None) or {}
        label = str(extra.get("action") or "")
        if label:
            return label
        # 非图集条目退回原文件名/目录名
        return action.action_name

    def _rebuild_action_buttons(self) -> None:
        """根据当前动作清单重建顶部动作快捷按钮（按首次出现顺序去重）。"""
        layout = self.action_buttons_layout
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        if self._ui_mode:
            self.action_buttons_row.setVisible(False)
            self.action_buttons_row.sync_height()
            return
        self.action_buttons_row.setVisible(True)
        seen: list[str] = []
        for action in self.actions:
            # 图集条目的 action_name 是完整文件名，直接用作按钮名会生成
            # 几千个按钮（实测 8.8 秒 + 界面卡死）。改用解析出的动作名
            # （idle / ride_run / attack…），数量恒定在个位数。
            name = self._action_label(action)
            if name and name not in seen:
                seen.append(name)
                if len(seen) >= _MAX_ACTION_BUTTONS:
                    break
        for name in seen:
            button = QPushButton(name)
            button.setCheckable(True)
            button.setProperty("actionButton", True)
            button.setToolTip(f"勾选所有朝向下的 {name} 动作")
            button.clicked.connect(
                lambda checked=False, n=name: self._on_action_button_toggled(n, checked)
            )
            layout.addWidget(button)
        self._sync_action_buttons()
        self.action_buttons_row.sync_height()

    def _sync_action_buttons(self) -> None:
        """根据当前选中状态刷新各动作按钮的 checked 态。

        一次遍历算完所有按钮状态。早期实现是「每个按钮都遍历全部动作」，
        条目上千时退化成 O(n²)（6913 条实测数秒级卡顿）。
        """
        totals: dict[str, int] = {}
        selected: dict[str, int] = {}
        for action in self.actions:
            label = self._action_label(action)
            if not label:
                continue
            total = action.transfer_file_count
            picked = self.selection.count_in(item.relative_path for item in action.transferable_files)
            totals[label] = totals.get(label, 0) + total
            selected[label] = selected.get(label, 0) + picked
        for index in range(self.action_buttons_layout.count()):
            button = self.action_buttons_layout.itemAt(index).widget()
            if not isinstance(button, QPushButton):
                continue
            label = button.text()
            total = totals.get(label, 0)
            picked = selected.get(label, 0)
            button.setChecked(total > 0 and picked >= total)

    def _on_action_button_toggled(self, name: str, checked: bool) -> None:
        """点击动作按钮：勾选/取消该动作在所有方向下的可传输文件。"""
        paths = self._action_button_paths(name)
        if not paths:
            # 无可传输文件时勾选不生效，同步回真实选中状态（避免“空点亮起”）。
            self._sync_action_buttons()
            return
        if checked:
            self.selection.add(paths)
        else:
            self.selection.remove(paths)
        self._refresh_selection_ui()

    def set_controls_enabled(self, enabled: bool) -> None:
        self.view.setEnabled(enabled)
        self.matrix_view.set_controls_enabled(enabled)
        for button in self.view_mode_buttons.values():
            button.setEnabled(enabled)
        self.search_edit.setEnabled(enabled)
        for button in self.filter_group.buttons():
            button.setEnabled(enabled)
        self.select_visible_button.setEnabled(enabled)
        self.select_changed_button.setEnabled(enabled)

    def select_visible(self) -> None:
        # 把当前筛选/搜索结果里看得见的动作全部加进勾选（原来勾的保留）
        for row in range(self.proxy.rowCount()):
            action = self.proxy.index(row, 0).data(ROLE_OBJECT)
            if isinstance(action, ActionDiffItem):
                self.selection.add(item.relative_path for item in action.transferable_files)
        self._refresh_selection_ui()

    def select_changed(self) -> None:
        """仅勾选所有有变更动作的可传输文件（替换当前选择，不受过滤和行高亮影响）。"""
        self.set_selected_paths(self._transferable_paths(self.actions))

    def toggle_highlighted(self) -> None:
        if self.view_mode == "matrix":
            self.matrix_view.toggle_current_selection()
            return
        paths = self._highlighted_transfer_paths()
        if not paths:
            return
        self.selection.toggle(paths)  # 已经全勾了就全取消，否则全勾上
        self._refresh_selection_ui()

    def clear_selection(self) -> None:
        self.set_selected_paths(set())

    def _highlighted_transfer_paths(self) -> set[str]:
        indexes = self.view.selectionModel().selectedRows(0)
        if not indexes and self.view.currentIndex().isValid():
            indexes = [self.view.currentIndex().siblingAtColumn(0)]
        paths: set[str] = set()
        for proxy_index in indexes:
            source_index = self.proxy.mapToSource(proxy_index)
            obj = source_index.data(ROLE_OBJECT)
            if isinstance(obj, ActionDiffItem):
                paths.update(item.relative_path for item in obj.transferable_files)
            elif isinstance(obj, FileDiffItem) and obj.is_transferable:
                paths.add(obj.relative_path)
        return paths

    def _build_action_row(self, action: ActionDiffItem) -> list[QStandardItem]:
        selection_item = QStandardItem()
        selection_item.setData("action", ROLE_KIND)
        selection_item.setData(action, ROLE_OBJECT)
        selection_item.setData(action.status, ROLE_STATUS)
        primary_node = action.source_node or action.target_node
        node_extra = getattr(primary_node, "extra", None) or {}
        is_ui = node_extra.get("layout") == "ui"

        if is_ui:
            display_rel = str(node_extra.get("display_relative_path") or action.relative_path)
            target_rel = str(node_extra.get("target_relative_path") or display_rel)
            search_parts = [action.action_name, display_rel, target_rel]
            if action.has_dimension_mismatch:
                search_parts.append("尺寸")
            if action.status == "conflict":
                search_parts.append("冲突")
            search_text = " ".join(part for part in search_parts if part)
        else:
            # 图集条目额外把角色ID/部件/方向/动作纳入搜索，便于「按角色筛」
            search_text = (
                str(node_extra["search_text"])
                if node_extra.get("layout") == "atlas" and node_extra.get("search_text")
                else f"{action.action_name} {action.relative_path}"
            )
        selection_item.setData(search_text, ROLE_SEARCH)
        selection_item.setData(action.transfer_file_count > 0, ROLE_TRANSFERABLE)
        if action.transfer_file_count:
            selection_item.setCheckable(True)
            selection_item.setUserTristate(True)
            selection_item.setCheckState(self._action_check_state(action))

        if action.file_diffs:
            placeholder = QStandardItem()
            placeholder.setData("placeholder", ROLE_KIND)
            selection_item.appendRow(
                [
                    placeholder,
                    QStandardItem(),
                    QStandardItem(),
                    QStandardItem("展开以查看文件"),
                    QStandardItem(),
                    QStandardItem(),
                    QStandardItem(),
                ]
            )

        direction_item = QStandardItem(self._direction_prefix(action))
        direction_item.setTextAlignment(Qt.AlignCenter)
        if is_ui:
            display_rel = str(node_extra.get("display_relative_path") or action.relative_path)
            target_rel = str(node_extra.get("target_relative_path") or display_rel)
            candidates = action.candidate_target_paths
            if action.status == "conflict":
                group_text = "来源重名冲突" if node_extra.get("source_collision") else f"冲突 ({len(candidates)} 个同名)"
            else:
                target_parent = PurePosixPath(target_rel).parent.as_posix()
                group_text = "根目录" if target_parent == "." else target_parent
                if node_extra.get("manual_override"):
                    group_text = f"📌 {group_text}"
            action_text = action.action_name
            tooltip_lines = [f"来源: {display_rel}"]
            if target_rel:
                tooltip_lines.append(f"目标: {target_rel}")
            if candidates:
                tooltip_lines.append("候选目标: " + ", ".join(candidates[:5]))
            row_tooltip = "\n".join(tooltip_lines)
        else:
            atlas_columns = self._atlas_columns(action)
            if atlas_columns:
                group_text, action_text = atlas_columns
            else:
                group_text, action_text = self._split_action_path(action.relative_path)
            row_tooltip = action.relative_path

        group_item = QStandardItem(group_text)
        group_item.setToolTip(row_tooltip)
        action_item = QStandardItem(action_text)
        action_item.setToolTip(row_tooltip)

        blocked_reasons = action.blocked_reasons
        status_color = STATUS_FOREGROUND.get(action.status, QColor("#96A1AD"))
        if is_ui and action.status == "only_left" and blocked_reasons:
            status_text = "新增(已拦截)"
            status_color = QColor("#96A1AD")
        else:
            status_text = STATUS_LABELS.get(action.status, action.status)
        if action.status in ACTION_HIGHLIGHT_STATUSES and not (is_ui and blocked_reasons):
            action_item.setForeground(status_color)
        elif action.status == "conflict":
            action_item.setForeground(status_color)
        status_item = QStandardItem(status_text)
        status_item.setData(action, ROLE_OBJECT)
        status_item.setForeground(status_color)
        if blocked_reasons:
            status_item.setToolTip("\n".join(blocked_reasons))

        change_item = QStandardItem(action.change_summary)
        mismatch_pair = action.dimension_mismatch_pair if is_ui else None
        if mismatch_pair is not None:
            (sw, sh), (tw, th) = mismatch_pair
            change_item.setText("⚠ 尺寸变")
            change_item.setForeground(DIMENSION_MISMATCH_FOREGROUND)
            bold_font = QFont(self.view.font())
            bold_font.setBold(True)
            change_item.setFont(bold_font)
            change_item.setToolTip(f"尺寸不一致预警：来源 {sw}×{sh} ≠ 目标 {tw}×{th}")
        elif is_ui and action.status == "conflict":
            change_item.setText("!")
            change_item.setForeground(STATUS_FOREGROUND["conflict"])
            if blocked_reasons:
                change_item.setToolTip("\n".join(blocked_reasons))
        elif is_ui and not node_extra.get("is_image", True):
            change_item.setToolTip("非图片文件")
        elif not is_ui and action.adds_extra_to_existing_target:
            counts = action.change_counts
            extra_count = counts["only_left"]
            right_only_count = counts["only_right"]
            change_item.setForeground(EXTRA_TO_TARGET_FOREGROUND)
            bold_font = QFont(self.view.font())
            bold_font.setBold(True)
            change_item.setFont(bold_font)
            if right_only_count:
                change_item.setToolTip(
                    f"强提示：SVN 目标已有该动作，来源多出 {extra_count} 个未同名文件"
                    f"（另有 {right_only_count} 个 SVN 原文件不会被覆盖），传输后会比 SVN 多出这些文件。"
                )
            else:
                change_item.setToolTip(
                    f"强提示：SVN 目标已有该动作，来源多出 {extra_count} 个文件，传输后会比 SVN 多出 {extra_count} 个文件。"
                )
        # 没有特别提示（如红色强提示、尺寸预警）时，用大白话解释 +N / ~N / -N 的意思
        if not change_item.toolTip():
            change_item.setToolTip(self._change_tooltip(action.change_counts))
        display_bytes = action.transfer_size_bytes
        if display_bytes == 0 and is_ui and action.file_diffs:
            display_bytes = action.file_diffs[0].size_bytes
        size_item = QStandardItem(self._format_size(display_bytes))
        size_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        if action.status == "same":
            for it in (direction_item, group_item, action_item, status_item, change_item, size_item):
                it.setForeground(status_color)
        return [selection_item, direction_item, group_item, action_item, status_item, change_item, size_item]

    def _build_file_row(self, item: FileDiffItem, *, parent_adds_extra: bool = False) -> list[QStandardItem]:
        selection_item = QStandardItem()
        selection_item.setData("file", ROLE_KIND)
        selection_item.setData(item, ROLE_OBJECT)
        if item.is_transferable:
            selection_item.setCheckable(True)
            selection_item.setCheckState(Qt.Checked if self.selection.contains(item.relative_path) else Qt.Unchecked)
        else:
            selection_item.setEnabled(False)
        direction_item = QStandardItem(self._file_direction(item))
        direction_item.setTextAlignment(Qt.AlignCenter)
        group_item = QStandardItem()
        file_item = QStandardItem(item.name)
        file_item.setToolTip(item.relative_path)
        status_color = STATUS_FOREGROUND.get(item.status, QColor("#96A1AD"))
        if item.status == "only_left" and item.blocked_reason:
            status_text = "新增(已拦截)"
            status_color = QColor("#96A1AD")
        else:
            status_text = STATUS_LABELS.get(item.status, item.status)
        if item.status in ACTION_HIGHLIGHT_STATUSES and not item.blocked_reason:
            file_item.setForeground(status_color)
        status_item = QStandardItem(status_text)
        status_item.setForeground(status_color)
        if item.blocked_reason:
            status_item.setToolTip(item.blocked_reason)
        change_item = QStandardItem()
        if item.has_dimension_mismatch and item.source_dimensions and item.target_dimensions:
            sw, sh = item.source_dimensions
            tw, th = item.target_dimensions
            change_item.setText("⚠ 尺寸变")
            change_item.setForeground(DIMENSION_MISMATCH_FOREGROUND)
            bold_font = QFont(self.view.font())
            bold_font.setBold(True)
            change_item.setFont(bold_font)
            change_item.setToolTip(f"尺寸不一致预警：来源 {sw}×{sh} ≠ 目标 {tw}×{th}")
        elif parent_adds_extra and item.status == "only_left":
            change_item.setText("+1")
            change_item.setForeground(EXTRA_TO_TARGET_FOREGROUND)
            bold_font = QFont(self.view.font())
            bold_font.setBold(True)
            change_item.setFont(bold_font)
            change_item.setToolTip("强提示：目标 SVN 已有该动作但无同名文件，传输后会在目标目录额外多出此文件")
        size_item = QStandardItem(self._format_size(item.size_bytes))
        size_item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
        if item.status == "same":
            for it in (direction_item, group_item, file_item, status_item, change_item, size_item):
                it.setForeground(status_color)
        return [selection_item, direction_item, group_item, file_item, status_item, change_item, size_item]

    def _on_expanded(self, proxy_index) -> None:
        source_index = self.proxy.mapToSource(proxy_index.siblingAtColumn(0))
        item = self.model.itemFromIndex(source_index)
        action = item.data(ROLE_OBJECT)
        if not isinstance(action, ActionDiffItem):
            return
        if item.rowCount() and item.child(0, 0).data(ROLE_KIND) != "placeholder":
            return
        self._updating_checks = True
        try:
            item.removeRows(0, item.rowCount())
            parent_adds_extra = action.adds_extra_to_existing_target
            for file_item in action.file_diffs:
                item.appendRow(self._build_file_row(file_item, parent_adds_extra=parent_adds_extra))
        finally:
            self._updating_checks = False

    def _on_item_changed(self, item: QStandardItem) -> None:
        if self._updating_checks or item.column() != 0:
            return
        kind = item.data(ROLE_KIND)
        obj = item.data(ROLE_OBJECT)
        if kind == "action" and isinstance(obj, ActionDiffItem):
            paths = {file_item.relative_path for file_item in obj.transferable_files}
            if item.checkState() == Qt.Checked:
                self.selection.add(paths)
            elif item.checkState() == Qt.Unchecked:
                self.selection.remove(paths)
            self._sync_loaded_children(item)
        elif kind == "file" and isinstance(obj, FileDiffItem):
            if item.checkState() == Qt.Checked:
                self.selection.add({obj.relative_path})
            else:
                self.selection.remove({obj.relative_path})
            self._sync_parent_check(item.parent())
        self._emit_selection()

    def _sync_all_checks(self) -> None:
        self._updating_checks = True
        try:
            for row in range(self.model.rowCount()):
                item = self.model.item(row, 0)
                action = item.data(ROLE_OBJECT)
                if isinstance(action, ActionDiffItem) and item.isCheckable():
                    item.setCheckState(self._action_check_state(action))
                    self._sync_loaded_children(item)
        finally:
            self._updating_checks = False

    def _sync_loaded_children(self, parent: QStandardItem) -> None:
        if parent.rowCount() and parent.child(0, 0).data(ROLE_KIND) == "placeholder":
            return
        for row in range(parent.rowCount()):
            child = parent.child(row, 0)
            file_item = child.data(ROLE_OBJECT)
            if isinstance(file_item, FileDiffItem) and child.isCheckable():
                child.setCheckState(Qt.Checked if self.selection.contains(file_item.relative_path) else Qt.Unchecked)

    def _sync_parent_check(self, parent: QStandardItem | None) -> None:
        if not parent:
            return
        action = parent.data(ROLE_OBJECT)
        if not isinstance(action, ActionDiffItem):
            return
        self._updating_checks = True
        try:
            parent.setCheckState(self._action_check_state(action))
        finally:
            self._updating_checks = False

    def _action_check_state(self, action: ActionDiffItem) -> Qt.CheckState:
        # 仓库给出 全勾 / 部分勾 / 没勾，这里翻译成 Qt 复选框的三种状态
        state = self.selection.state_of(item.relative_path for item in action.transferable_files)
        return {ALL: Qt.Checked, PARTIAL: Qt.PartiallyChecked}.get(state, Qt.Unchecked)

    def _on_filter_changed(self, button: QPushButton) -> None:
        self._apply_status_filter(str(button.property("filterValue")))

    def _on_search_changed(self, text: str) -> None:
        self.proxy.set_search_text(text)
        self.matrix_view.set_filter(self.proxy.status_filter, self.proxy.search_text)
        self._update_visible_label()

    def _update_visible_label(self) -> None:
        unit = "个可见资源" if self._ui_mode else "个可见动作"
        text = f"{self.proxy.rowCount()} {unit}"
        if self._auto_relaxed:
            text = f"{text}（无待更新，已显示全部）"
        self.visible_label.setText(text)

    def _update_filter_counts(self) -> None:
        counts = {
            "transfer": sum(action.transfer_file_count > 0 for action in self.actions),
            "only_left": sum(action.status == "only_left" for action in self.actions),
            "different": sum(action.status == "different" for action in self.actions),
            "conflict": sum(action.status == "conflict" for action in self.actions),
            "same": sum(action.status == "same" for action in self.actions),
            # 下面两项对应新增的按钮；有了它们，除「待更新」外各项数字加起来正好等于「全部」
            # （「待更新」是「新增 + 内容变更」里真正能传的部分，和其他项有重叠，不参与相加）
            "only_right": sum(action.status == "only_right" for action in self.actions),
            "unknown": sum(action.status == "unknown" for action in self.actions),
            "all": len(self.actions),
        }
        for value, button in self.filter_buttons.items():
            button.setText(f"{button.property('baseLabel')} {counts[value]}")
        self._sync_conflict_filter_visibility()
        self.filter_bar.sync_height()

    def _show_context_menu(self, pos) -> None:
        proxy_index = self.view.indexAt(pos)
        if not proxy_index.isValid():
            return
        source_index = self.proxy.mapToSource(proxy_index.siblingAtColumn(0))
        while source_index.parent().isValid():
            source_index = source_index.parent()
        action = source_index.data(ROLE_OBJECT)
        if not isinstance(action, ActionDiffItem):
            return
        primary_node = action.source_node or action.target_node
        extra = getattr(primary_node, "extra", None) or {}
        if extra.get("layout") != "ui":
            return

        menu = QMenu(self)
        candidates = action.candidate_target_paths
        if candidates:
            for cand in candidates:
                menu.addAction(
                    f"覆盖到 → {cand}",
                    lambda checked=False, s=action.relative_path, t=cand: self.conflict_target_selected.emit(s, t),
                )
            menu.addSeparator()
        if extra.get("manual_override"):
            menu.addAction(
                "取消手动指定目标",
                lambda checked=False, s=action.relative_path: self.conflict_target_selected.emit(s, ""),
            )
            menu.addSeparator()

        display_rel = str(extra.get("display_relative_path") or action.relative_path)
        target_rel = str(extra.get("target_relative_path") or "")
        menu.addAction(
            "复制来源相对路径",
            lambda checked=False, text=display_rel: QApplication.clipboard().setText(text),
        )
        if target_rel:
            menu.addAction(
                "复制目标相对路径",
                lambda checked=False, text=target_rel: QApplication.clipboard().setText(text),
            )
        try:
            menu.exec(self.view.viewport().mapToGlobal(pos))
        finally:
            menu.deleteLater()

    def _on_current_changed(self, current, _previous) -> None:
        self._emit_action(current)

    def _on_clicked(self, proxy_index) -> None:
        """单击行切换当前预览；第 0 列复选框由 Qt 内置处理。"""
        # 单击不改变勾选状态，避免浏览时误操作。
        # 勾选通过：复选框点击（第 0 列）、空格快捷键、方向/动作快捷按钮。
        pass

    def _on_matrix_action_selected(self, relative_path: str) -> None:
        """矩阵点击切换预览：同步列表当前行位置但不重复发出 action_selected。"""
        if relative_path.casefold() == self._current_action_path.casefold():
            return
        self._current_action_path = relative_path
        row = next(
            (
                index
                for index, action in enumerate(self.actions)
                if action.relative_path.casefold() == relative_path.casefold()
            ),
            None,
        )
        if row is not None:
            mapped = self.proxy.mapFromSource(self.model.index(row, 0))
            if mapped.isValid():
                selection = self.view.selectionModel()
                selection.blockSignals(True)
                try:
                    self.view.setCurrentIndex(mapped)
                finally:
                    selection.blockSignals(False)
        self.action_selected.emit(relative_path)

    def _emit_action(self, proxy_index) -> None:
        if not proxy_index.isValid():
            return
        source_index = self.proxy.mapToSource(proxy_index.siblingAtColumn(0))
        while source_index.parent().isValid():
            source_index = source_index.parent()
        action = source_index.data(ROLE_OBJECT)
        if isinstance(action, ActionDiffItem):
            self._current_action_path = action.relative_path
            self.matrix_view.set_current_action(action.relative_path)
            self.action_selected.emit(action.relative_path)

    def _emit_selection(self) -> None:
        self.selection_changed.emit(self.selection.paths)

    @staticmethod
    def _format_size(size: int) -> str:
        if size >= 1024 ** 3:
            return f"{size / 1024 ** 3:.2f} GB"
        if size >= 1024 ** 2:
            return f"{size / 1024 ** 2:.1f} MB"
        if size >= 1024:
            return f"{size / 1024:.1f} KB"
        return f"{size} B" if size else "—"

    def _apply_headers(self) -> None:
        """设置清单表头文字，并隐藏第 1 列（复制箭头列）。

        第 1 列原来叫「方向」，显示的是复制箭头 →、= 或 SVN。传输方向固定是来源 → 目标，
        这一列和「状态」列说的是同一件事，还和角色朝向（E/N/NW…）撞名，所以隐藏。
        这里只是不显示，列本身和数据都还在，其他代码按列号取数据不受影响。
        """
        item_header = "文件" if self._ui_mode else "动作"
        self.model.setHorizontalHeaderLabels(
            ["选择", "传输", self._group_header(), item_header, "状态", "变化", "大小"]
        )
        change_header = self.model.horizontalHeaderItem(5)
        if change_header is not None:
            change_header.setToolTip(CHANGE_LEGEND)
        self.view.setColumnHidden(1, True)

    def _fit_text_columns(self) -> None:
        """朝向/目录、动作/文件、状态、变化、大小这几列：文字显示不全时，加宽到刚好放得下。"""
        for column in (2, 3, 4, 5, 6):
            texts = []
            for row in range(self.model.rowCount()):
                item = self.model.item(row, column)
                if item is not None:
                    texts.append((item.text(), item.font().bold()))
            widen_to_fit(self.view, column, texts)

    def _group_header(self) -> str:
        """第二列的标题：UI 资源模式叫「目标位置」；动作都在朝向文件夹下叫「朝向」；否则叫「目录」。"""
        if self._ui_mode:
            return "目标位置"
        for action in self.actions:
            if self._atlas_columns(action) is not None:
                # 图集条目这一列显示的是「角色ID/部件」，不是朝向
                return "目录"
            group, _name = self._split_action_path(action.relative_path)
            if group.casefold() not in _DIRECTION_NAMES:
                return "目录"
        # 清单为空，或者所有动作都在 E/N/NW… 这类朝向文件夹下
        return "朝向"

    @staticmethod
    def _change_tooltip(counts: dict[str, int]) -> str:
        """把「变化」列的 +8 ~1 -4 翻译成一句句大白话。"""
        lines: list[str] = []
        if counts.get("only_left"):
            lines.append(f"+{counts['only_left']}：{counts['only_left']} 个新文件，SVN 里还没有")
        if counts.get("different"):
            lines.append(f"~{counts['different']}：{counts['different']} 个文件内容有变化，传输会覆盖 SVN 旧文件")
        if counts.get("only_right"):
            lines.append(f"-{counts['only_right']}：{counts['only_right']} 个文件只在 SVN 里有，不会被删除")
        return "\n".join(lines) if lines else "来源和 SVN 完全一致"

    @staticmethod
    def _direction_prefix(action: ActionDiffItem) -> str:
        if action.transfer_file_count:
            return "→"
        if action.status == "only_right":
            return "SVN"
        if action.status == "same":
            return "="
        return "—"

    @staticmethod
    def _file_direction(item: FileDiffItem) -> str:
        if item.is_transferable:
            return "→"
        if item.status == "only_right":
            return "SVN"
        if item.status == "same":
            return "="
        return "—"

    @staticmethod
    def _split_action_path(relative_path: str) -> tuple[str, str]:
        """拆出清单的「目录」「动作」两列。

        传统序列帧：目录 = 父目录名，动作 = 目录名。
        图集条目：目录 = 「角色ID/部件」（无部件时只显示角色ID），
        动作 = 动作名（idle / ride_run 等）；未解析出动作时退回文件名。
        """
        path = PurePosixPath(relative_path)
        parent = path.parent.as_posix()
        return ("—" if parent == "." else parent, path.name)

    @staticmethod
    def _atlas_columns(action: ActionDiffItem) -> tuple[str, str] | None:
        """图集条目的（目录列, 动作列）；非图集条目返回 None。"""
        node = action.source_node or action.target_node
        extra = getattr(node, "extra", None) or {}
        if not extra.get("layout") == "atlas":
            return None
        group = str(extra.get("group_label") or "—")
        action_name = str(extra.get("action") or "") or Path(action.relative_path).name
        return (group, action_name)
