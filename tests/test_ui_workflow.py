from __future__ import annotations

import importlib.util
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from models.action_diff import ActionDiffItem, FileDiffItem
from models.preview_item import PreviewItem


HAS_QT = importlib.util.find_spec("PySide6") is not None

if HAS_QT:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QEvent, QItemSelectionModel, QPoint, QSettings, QTimer, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QAbstractButton, QApplication, QHeaderView, QMessageBox
    from PIL import Image

    from controllers.main_controller import MainController
    from utils.app_info import create_app_settings
    from utils.path_matcher import normalize_path
    from views.action_diff_panel import ActionDiffPanel
    from views.first_run_setup_dialog import FirstRunSetupDialog
    from views.main_window import MainWindow
    from views.preview_panel import PreviewPanel, SinglePreviewWidget
    from views.redundancy_dialog import RedundancyDialog
    from views.transfer_history_dialog import TransferHistoryDialog
    from views.transfer_panel import TransferPanel
    from views.transfer_preview_dialog import TransferPreviewDialog


def _thread_settled(thread) -> bool:
    """线程已结束或其 C++ 对象已被 Qt 删除（簿记 lambda 尚未送达）都视为收尾完成。"""
    try:
        return not thread.isRunning()
    except RuntimeError:
        return True


@unittest.skipUnless(HAS_QT, "需要安装 PySide6")
class UiWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.settings_dir = tempfile.TemporaryDirectory()
        cls._prev_format = QSettings.defaultFormat()
        QSettings.setDefaultFormat(QSettings.IniFormat)
        QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, cls.settings_dir.name)
        cls.app = QApplication.instance() or QApplication([])

    @classmethod
    def tearDownClass(cls) -> None:
        QSettings.setDefaultFormat(cls._prev_format)
        cls.settings_dir.cleanup()

    def test_action_selection_survives_search_filter(self) -> None:
        files = [
            FileDiffItem("player/idle/idle_001.png", "idle_001.png", "different", "source", "target", 100),
            FileDiffItem("player/idle/idle_002.png", "idle_002.png", "only_left", "source", None, 200),
        ]
        action = ActionDiffItem("player/idle", "idle", "player/idle", "different", None, None, files)
        panel = ActionDiffPanel()
        panel.populate([action])

        panel.select_changed()
        selected_before = set(panel.selected_paths)
        panel.search_edit.setText("missing")
        panel.search_edit.setText("idle")

        self.assertEqual(selected_before, {item.relative_path for item in files})
        self.assertEqual(panel.selected_paths, selected_before)
        self._dispose(panel)

    def test_ctrl_shift_style_highlight_can_select_multiple_actions(self) -> None:
        actions = [
            ActionDiffItem(
                action_id=name,
                action_name=name,
                relative_path=f"player/{name}",
                status="different",
                source_node=None,
                target_node=None,
                file_diffs=[
                    FileDiffItem(
                        f"player/{name}/{name}_001.png",
                        f"{name}_001.png",
                        "different",
                        "source",
                        "target",
                        100,
                    )
                ],
            )
            for name in ["attack", "idle", "run"]
        ]
        panel = ActionDiffPanel()
        panel.populate(actions)
        self.assertEqual(panel.model.item(0, 1).text(), "→")
        self.assertEqual(panel.model.item(0, 2).text(), "player")
        self.assertEqual(panel.model.item(0, 3).text(), "attack")
        self.assertEqual(panel.model.columnCount(), 7)
        selection = panel.view.selectionModel()
        selection.select(
            panel.proxy.index(0, 0),
            QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows,
        )
        selection.select(
            panel.proxy.index(1, 0),
            QItemSelectionModel.Select | QItemSelectionModel.Rows,
        )

        panel.toggle_highlighted()

        self.assertEqual(
            panel.selected_paths,
            {"player/attack/attack_001.png", "player/idle/idle_001.png"},
        )
        self._dispose(panel)

    def test_select_changed_checks_only_changed_actions(self) -> None:
        def make_action(name: str, file_status: str) -> ActionDiffItem:
            return ActionDiffItem(
                action_id=f"NW/{name}",
                action_name=name,
                relative_path=f"NW/{name}",
                status=file_status,
                source_node=None,
                target_node=None,
                file_diffs=[
                    FileDiffItem(
                        f"NW/{name}/{name}_001.png",
                        f"{name}_001.png",
                        file_status,
                        "source" if file_status != "same" else None,
                        "target" if file_status != "only_left" else None,
                        100,
                    )
                ],
            )

        actions = [
            make_action("idle", "different"),
            make_action("run", "only_left"),
            make_action("walk", "same"),
        ]
        panel = ActionDiffPanel()
        panel.populate(actions)
        panel.set_selected_paths({"NW/idle/idle_001.png"})

        panel.select_changed()

        self.assertEqual(
            panel.selected_paths,
            {"NW/idle/idle_001.png", "NW/run/run_001.png"},
        )
        self._dispose(panel)

    def test_log_levels_use_standard_colors(self) -> None:
        panel = TransferPanel()
        panel.append_log("文件完成", "success")
        panel.append_log("文件失败", "error")
        colors: list[str] = []
        block = panel.log.document().begin()
        while block.isValid():
            iterator = block.begin()
            if not iterator.atEnd():
                colors.append(iterator.fragment().charFormat().foreground().color().name())
            block = block.next()

        self.assertEqual(colors, ["#4caf50", "#ff6b5e"])
        self._dispose(panel)

    def test_file_rows_are_created_when_action_expands(self) -> None:
        file_item = FileDiffItem("idle/idle_001.png", "idle_001.png", "different", "source", "target", 100)
        action = ActionDiffItem("idle", "idle", "idle", "different", None, None, [file_item])
        panel = ActionDiffPanel()
        panel.populate([action])
        source_parent = panel.model.item(0, 0)
        self.assertEqual(source_parent.child(0, 0).data(Qt.UserRole + 1), "placeholder")

        panel._on_expanded(panel.proxy.index(0, 0))

        self.assertEqual(source_parent.rowCount(), 1)
        self.assertEqual(source_parent.child(0, 1).text(), "→")
        self.assertEqual(source_parent.child(0, 3).text(), "idle_001.png")
        self._dispose(panel)

    def test_direction_buttons_toggle_all_actions_in_direction(self) -> None:
        actions = [
            ActionDiffItem(
                action_id=f"{direction}-{name}",
                action_name=name,
                relative_path=f"{direction}/{name}",
                status="different",
                source_node=None,
                target_node=None,
                file_diffs=[
                    FileDiffItem(
                        f"{direction}/{name}/{name}_001.png",
                        f"{name}_001.png",
                        "different",
                        "source",
                        "target",
                        100,
                    )
                ],
            )
            for direction, name in [("NW", "idle"), ("SE", "idle"), ("E", "run")]
        ]
        panel = ActionDiffPanel()
        panel.populate(actions)

        layout = panel.direction_buttons_layout
        buttons = [layout.itemAt(index).widget() for index in range(layout.count())]
        self.assertEqual([button.text() for button in buttons], ["E", "NW", "SE"])
        self.assertFalse(panel.direction_buttons_row.isHidden())

        nw_button = buttons[1]
        nw_button.click()
        self.assertEqual(panel.selected_paths, {"NW/idle/idle_001.png"})
        self.assertTrue(nw_button.isChecked())

        nw_button.click()
        self.assertEqual(panel.selected_paths, set())
        self.assertFalse(nw_button.isChecked())
        self._dispose(panel)

    def test_direction_row_hidden_for_flat_action_structure(self) -> None:
        files = [FileDiffItem("idle/idle_001.png", "idle_001.png", "different", "source", "target", 100)]
        action = ActionDiffItem("idle", "idle", "idle", "different", None, None, files)
        panel = ActionDiffPanel()
        panel.populate([action])

        self.assertTrue(panel.direction_buttons_row.isHidden())
        self.assertEqual(panel.direction_buttons_layout.count(), 0)
        self._dispose(panel)

    @staticmethod
    def _make_direction_action(direction: str, name: str, status: str) -> ActionDiffItem:
        return ActionDiffItem(
            action_id=f"{direction}/{name}",
            action_name=name,
            relative_path=f"{direction}/{name}",
            status=status,
            source_node=None,
            target_node=None,
            file_diffs=[
                FileDiffItem(
                    f"{direction}/{name}/{name}_001.png",
                    f"{name}_001.png",
                    status,
                    "source" if status != "only_right" else None,
                    "target" if status != "only_left" else None,
                    100,
                )
            ],
        )

    def test_direction_compass_context_marks_availability_and_changes(self) -> None:
        actions = [
            self._make_direction_action("SE", "idle", "different"),
            self._make_direction_action("N", "idle", "same"),
            self._make_direction_action("W", "idle", "only_left"),
            self._make_direction_action("W", "run", "same"),
        ]
        panel = ActionDiffPanel()
        panel.populate(actions)
        widget = SinglePreviewWidget("来源｜新动作", "source")
        widget.set_direction_context("SE", "idle", panel.directions_for("idle"), panel.all_directions())

        compass = widget.compass
        buttons = {direction: compass.button_for(direction) for direction in ("SE", "N", "W")}
        self.assertTrue(compass.isVisibleTo(widget.canvas))
        self.assertTrue(buttons["SE"].isEnabled() and buttons["SE"].isChecked())
        self.assertEqual(buttons["SE"].change_color, "#e0a040")
        self.assertTrue(buttons["N"].isEnabled() and not buttons["N"].isChecked())
        self.assertEqual(buttons["N"].toolTip(), "预览 N/idle")
        self.assertIsNone(buttons["N"].change_color)
        self.assertTrue(buttons["W"].isEnabled())
        self.assertEqual(buttons["W"].change_color, "#4caf50")
        for direction in ("NW", "NE", "E", "SW", "S"):
            self.assertTrue(compass.button_for(direction).isHidden())

        received: list[str] = []
        widget.direction_clicked.connect(received.append)
        buttons["N"].click()
        self.assertEqual(received, ["N"])

        # run 只在 W 下存在：其余方向禁用且不可触发
        widget.set_direction_context("W", "run", panel.directions_for("run"), panel.all_directions())
        self.assertTrue(buttons["W"].isEnabled() and buttons["W"].isChecked())
        self.assertFalse(buttons["N"].isEnabled())
        received.clear()
        buttons["N"].click()
        self.assertEqual(received, [])

        # 无上下文（未选动作/无方向层）时整层隐藏
        widget.set_direction_context("", "", {}, set())
        self.assertTrue(compass.isHidden())
        self._dispose(panel)
        self._dispose(widget)

    def test_direction_compass_matches_case_insensitive_directions(self) -> None:
        actions = [self._make_direction_action("nw", "idle", "different")]
        panel = ActionDiffPanel()
        panel.populate(actions)
        widget = SinglePreviewWidget("来源｜新动作", "source")
        widget.set_direction_context("nw", "idle", panel.directions_for("idle"), panel.all_directions())

        nw = widget.compass.button_for("NW")
        self.assertTrue(nw.isVisibleTo(widget.canvas) and nw.isEnabled())
        received: list[str] = []
        widget.direction_clicked.connect(received.append)
        nw.click()
        self.assertEqual(received, ["NW"])
        self._dispose(panel)
        self._dispose(widget)

    def test_compass_button_hit_by_real_mouse_click(self) -> None:
        """真实鼠标命中测试：覆盖层绝不能挡住方向按钮的点击。

        QTest 的 QWidget 重载会把事件直接发给目标控件、绕过命中测试，测不出
        覆盖层挡点击的问题（WA_TransparentForMouseEvents 就曾导致整棵子树
        收不到真实点击）；必须走 windowHandle 的窗口级分发路径。
        """
        widget = SinglePreviewWidget("来源｜新动作", "source")
        widget.set_direction_context("NW", "attack", {"NW": "same", "N": "same"}, {"NW", "N"})
        widget.resize(420, 480)
        widget.show()
        self.app.processEvents()

        button = widget.compass.button_for("N")
        received: list[str] = []
        widget.direction_clicked.connect(received.append)
        window_pos = widget.mapFromGlobal(button.mapToGlobal(button.rect().center()))
        QTest.mouseClick(widget.windowHandle(), Qt.LeftButton, Qt.NoModifier, window_pos)
        self.assertEqual(received, ["N"])
        self._dispose(widget)

    def test_compass_nine_grid_cell_click_outside_text_switches_direction(self) -> None:
        """九宫格罗盘：点击方向格子的空白区域也能切换朝向，中央格和隐藏方向不拦截。"""
        widget = SinglePreviewWidget("来源｜新动作", "source")
        widget.set_direction_context("NW", "attack", {"NW": "same", "N": "same"}, {"NW", "N"})
        widget.resize(420, 480)
        widget.show()
        self.app.processEvents()

        n_cell = widget.compass.cell_for("N")
        n_button = widget.compass.button_for("N")
        self.assertIsNotNone(n_cell)
        self.assertIsNotNone(n_button)
        # 在顶部中格的左下角空白处点击（远离中间的 "N" 文字按钮）
        blank_local = n_cell.rect().bottomLeft() + QPoint(10, -10)
        self.assertFalse(n_button.geometry().contains(blank_local))

        received: list[str] = []
        widget.direction_clicked.connect(received.append)
        QTest.mouseClick(
            widget.windowHandle(),
            Qt.LeftButton,
            Qt.NoModifier,
            widget.mapFromGlobal(n_cell.mapToGlobal(blank_local)),
        )
        self.assertEqual(received, ["N"])

        # 点击中央格子与未启用的 E 格子都不应触发朝向切换
        received.clear()
        center_pos = widget.mapFromGlobal(widget.compass.mapToGlobal(widget.compass.rect().center()))
        QTest.mouseClick(widget.windowHandle(), Qt.LeftButton, Qt.NoModifier, center_pos)
        e_cell = widget.compass.cell_for("E")
        self.assertIsNotNone(e_cell)
        QTest.mouseClick(
            widget.windowHandle(),
            Qt.LeftButton,
            Qt.NoModifier,
            widget.mapFromGlobal(e_cell.mapToGlobal(e_cell.rect().center())),
        )
        self.assertEqual(received, [])
        self._dispose(widget)

    def test_compass_checked_button_paints_gold_background(self) -> None:
        """真实渲染测试：当前方向按钮的金色底必须真的画出来。

        以前罗盘用了不带选择器的透明背景样式，把按钮选中时的金色底盖成了透明。
        只检查 isChecked() 测不出这种问题，所以这里把按钮截成图片，直接看像素颜色。
        必须用真实的 MainWindow，因为按钮的金色样式写在主窗口样式表里。
        """
        window = MainWindow()
        preview = window.preview_panel.left_preview
        # 罗盘开关可能被别的测试关掉并记住了，这里显式打开
        window.preview_panel.set_compass_visible(True)
        # 当前预览 SE/attack；NW 下也有同名动作（可点击但未选中）
        preview.set_direction_context("SE", "attack", {"SE": "different", "NW": "same"}, {"SE", "NW"})
        window.resize(1440, 900)
        window.show()
        self.app.processEvents()

        def edge_color(direction: str):
            """取按钮左侧内边距里的一个像素：避开中间的文字和右上角的状态圆点。"""
            image = preview.compass.button_for(direction).grab().toImage()
            ratio = image.devicePixelRatio() or 1.0
            return image.pixelColor(int(4 * ratio), image.height() // 2)

        def distance_to_gold(color) -> int:
            """和金色 #D4AF37 (212, 175, 55) 的差距，0 表示完全一样。"""
            return abs(color.red() - 212) + abs(color.green() - 175) + abs(color.blue() - 55)

        self.assertTrue(preview.compass.button_for("SE").isChecked())
        # 选中的 SE：底色应接近金色
        self.assertLess(distance_to_gold(edge_color("SE")), 40)
        # 未选中的 NW：底色应明显不是金色，这样当前方向才能一眼区分出来
        self.assertGreater(distance_to_gold(edge_color("NW")), 120)
        self._dispose(window)

    def test_filter_counts_add_up_to_all_including_target_only(self) -> None:
        """各状态筛选的数字加起来应等于「全部」（「待更新」与其他项重叠，不参与相加）。

        以前缺少「仅 SVN 有」按钮，SVN 里独有的动作没有入口，数字对不上。
        """
        actions = [
            self._make_direction_action("SE", "attack", "different"),
            self._make_direction_action("SE", "idle", "only_left"),
            self._make_direction_action("S", "idle", "same"),
            self._make_direction_action("NW", "attack", "only_right"),
            self._make_direction_action("N", "attack", "only_right"),
        ]
        panel = ActionDiffPanel()
        panel.populate(actions)

        def count(value: str) -> int:
            """按钮文字形如「仅 SVN 有 2」，取最后的数字。"""
            return int(panel.filter_buttons[value].text().split()[-1])

        self.assertEqual(count("only_right"), 2)
        parts = ("only_left", "different", "conflict", "same", "only_right", "unknown")
        self.assertEqual(sum(count(value) for value in parts), count("all"))

        # 没有「无法判断」的动作时，这个按钮不显示
        self.assertTrue(panel.filter_buttons["unknown"].isHidden())

        # 点「仅 SVN 有」：只显示 SVN 里独有的那 2 个动作
        panel.filter_buttons["only_right"].click()
        self.assertEqual(panel.proxy.rowCount(), 2)

        # 出现「无法判断」的动作后，按钮自动显示，数字也对
        panel.populate(actions + [self._make_direction_action("E", "run", "unknown")])
        self.assertFalse(panel.filter_buttons["unknown"].isHidden())
        self.assertEqual(count("unknown"), 1)
        self._dispose(panel)

    def test_target_name_mismatch_warns_and_link_creates_same_name_folder(self) -> None:
        """来源和目标文件夹名不同时：目标框显示红色警告；点链接会新建同名文件夹并切换过去。

        对应真实问题：来源是角色 503094，目标却选成了装着所有角色的总目录，
        直接传输会把文件写到总目录下面。
        """
        settings = create_app_settings()
        settings.clear()
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            source = base / "Render_Output" / "503094"
            (source / "NW" / "attack").mkdir(parents=True)
            Image.new("RGB", (8, 8), "red").save(source / "NW" / "attack" / "attack_001.png")
            container = base / "角色输出图_版署"
            (container / "503122" / "NW" / "attack").mkdir(parents=True)

            controller = MainController()
            controller.on_paths_changed(str(source), str(container))
            self._wait_until(lambda: not controller._scan_in_progress, timeout=10.0)
            field = controller.source_target_bar.target_field
            # 目标是总目录：应提示不同名，并给出「新建」链接
            self.assertIn("503094", field.warning_message())
            self.assertIn("新建", field.role_label.text())

            # 模拟点击链接：新建 角色输出图_版署/503094 并切换目标，警告随之消失
            field.role_label.linkActivated.emit("fix")
            self._wait_until(lambda: not controller._scan_in_progress, timeout=10.0)
            self.assertTrue((container / "503094").is_dir())
            self.assertEqual(controller.state.right_root_path, normalize_path(str(container / "503094")))
            self.assertEqual(field.warning_message(), "")
            self._wait_threads_released(controller)
            self._dispose(controller)
        settings.clear()
        settings.sync()

    def test_transfer_preview_requires_confirm_when_target_name_differs(self) -> None:
        """目标与来源不同名时，确认窗口必须先勾选「我已确认」才能开始传输。"""
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "503094"
            target = root / "角色输出图_版署"
            relative = "NW/attack/attack_001.png"
            (source / relative).parent.mkdir(parents=True)
            (source / relative).write_bytes(b"new-frame")
            action_map = {relative: "NW/attack"}

            dialog = TransferPreviewDialog(
                str(source), str(target), [relative], action_map, name_mismatch=("503094", "角色输出图_版署")
            )
            self.assertFalse(dialog.name_mismatch_label.isHidden())
            self.assertIn("角色输出图_版署", dialog.name_mismatch_label.text())
            # 没勾确认框：不能开始
            self.assertFalse(dialog.confirm_button.isEnabled())
            dialog.name_mismatch_checkbox.setChecked(True)
            self.assertTrue(dialog.confirm_button.isEnabled())
            dialog.name_mismatch_checkbox.setChecked(False)
            self.assertFalse(dialog.confirm_button.isEnabled())

            # 同名（不传 name_mismatch）时：没有红字和确认框，按钮直接可点
            normal = TransferPreviewDialog(str(source), str(target), [relative], action_map)
            self.assertTrue(normal.name_mismatch_label.isHidden())
            self.assertTrue(normal.name_mismatch_checkbox.isHidden())
            self.assertTrue(normal.confirm_button.isEnabled())
            self._dispose(dialog)
            self._dispose(normal)

    def test_list_headers_hide_copy_arrow_and_explain_change_symbols(self) -> None:
        """清单表头：隐藏每行都一样的复制箭头列；角色朝向结构时第二列叫「朝向」；「变化」列有说明。"""
        panel = ActionDiffPanel()
        panel.populate(
            [
                self._make_direction_action("SE", "attack", "different"),
                self._make_direction_action("NW", "idle", "only_left"),
            ]
        )

        def header_text(column: int) -> str:
            return panel.model.horizontalHeaderItem(column).text()

        # 第 1 列（复制箭头 →）隐藏：传输方向固定是来源 → 目标，每行都一样
        self.assertTrue(panel.view.isColumnHidden(1))
        # 动作都在 SE / NW 这类朝向文件夹下：第二列叫「朝向」
        self.assertEqual(header_text(2), "朝向")
        # 「变化」列：表头有符号说明，单元格有大白话说明（第 0 行是 SE/attack，1 个文件内容变化）
        self.assertIn("~N", panel.model.horizontalHeaderItem(5).toolTip())
        self.assertIn("内容有变化", panel.model.item(0, 5).toolTip())
        self.assertEqual(panel.filter_buttons["only_right"].property("baseLabel"), "仅 SVN 有")

        # 普通多层目录（player 不是朝向名）：第二列仍叫「目录」，箭头列依然隐藏
        panel.populate([self._make_direction_action("player", "idle", "different")])
        self.assertEqual(header_text(2), "目录")
        self.assertTrue(panel.view.isColumnHidden(1))

        # UI 资源模式：第二列叫「目标位置」，第四列叫「文件」
        panel.set_ui_mode(True)
        self.assertEqual(header_text(2), "目标位置")
        self.assertEqual(header_text(3), "文件")
        self._dispose(panel)

    def test_selection_summary_uses_resource_unit_in_ui_mode(self) -> None:
        """底部选择摘要：动作模式说「个动作」，UI 资源模式说「个资源」。"""
        panel = TransferPanel()
        panel.set_selection_summary(2, 5, 2048)
        self.assertIn("2 个动作", panel.selection_label.text())
        panel.set_ui_mode(True)
        panel.set_selection_summary(2, 5, 2048)
        self.assertIn("2 个资源", panel.selection_label.text())
        self._dispose(panel)

    def test_tools_menu_holds_rare_actions_and_no_duplicate_clear_selection(self) -> None:
        """顶部：「冗余帧扫描」「清空」收进「工具」菜单；整个窗口只剩底部一个「清空选择」。"""
        window = MainWindow()
        bar = window.source_target_bar
        menu_texts = [action.text() for action in bar.tools_menu.actions() if not action.isSeparator()]
        self.assertEqual(menu_texts, ["冗余帧扫描", "传输历史", "打开备份目录", "默认路径配置", "清空界面"])

        # 顶部不再有单独的「清空」「冗余帧扫描」按钮
        top_texts = {button.text() for button in bar.findChildren(QAbstractButton)}
        self.assertNotIn("清空", top_texts)
        self.assertNotIn("冗余帧扫描", top_texts)
        # 「清空选择」只剩底部那一个
        clear_buttons = [b for b in window.findChildren(QAbstractButton) if b.text() == "清空选择"]
        self.assertEqual(len(clear_buttons), 1)

        # 点菜单项，发出的信号和以前点按钮一样
        received: list[str] = []
        bar.redundancy_scan_requested.connect(lambda: received.append("scan"))
        bar.transfer_history_requested.connect(lambda: received.append("history"))
        bar.open_backup_dir_requested.connect(lambda _path: received.append("open"))
        bar.default_paths_setup_requested.connect(lambda: received.append("defaults"))
        bar.clear_requested.connect(lambda: received.append("clear"))
        bar.redundancy_action.trigger()
        bar.transfer_history_action.trigger()
        bar.open_backup_dir_action.trigger()
        bar.default_paths_action.trigger()
        bar.clear_action.trigger()
        self.assertEqual(received, ["scan", "history", "open", "defaults", "clear"])

        # 扫描/传输进行中：不能清空、不能冗余扫描、不能打开传输历史或默认路径配置；打开备份目录不受影响
        bar.set_busy(True)
        self.assertFalse(bar.clear_action.isEnabled())
        self.assertFalse(bar.redundancy_action.isEnabled())
        self.assertFalse(bar.transfer_history_action.isEnabled())
        self.assertFalse(bar.default_paths_action.isEnabled())
        self.assertTrue(bar.open_backup_dir_action.isEnabled())
        bar.set_busy(False)
        self._dispose(window)

    def test_preview_canvases_use_same_neutral_background(self) -> None:
        """真实渲染测试：来源、目标两个预览画布的底色相同，而且是中性灰（不偏蓝也不偏棕）。"""
        window = MainWindow()
        window.resize(1440, 900)
        window.show()
        self.app.processEvents()
        colors = []
        for preview in (window.preview_panel.left_preview, window.preview_panel.right_preview):
            # 截整个预览面板的图，再取画布左侧中间的一个像素（避开居中的提示文字和四角的罗盘）
            image = preview.grab().toImage()
            ratio = image.devicePixelRatio() or 1.0
            point = preview.canvas.mapTo(preview, QPoint(12, preview.canvas.height() // 2))
            color = image.pixelColor(int(point.x() * ratio), int(point.y() * ratio))
            rgb = (color.red(), color.green(), color.blue())
            # 中性灰：红、绿、蓝三个数差不多（以前来源偏蓝相差 27，目标偏棕相差 18）
            self.assertLessEqual(max(rgb) - min(rgb), 12, f"画布底色不是中性灰: {rgb}")
            colors.append(rgb)
        self.assertEqual(colors[0], colors[1])
        self._dispose(window)

    def test_transfer_preview_flags_svn_uncommitted_changes(self) -> None:
        """要覆盖的文件在 SVN 有未提交修改：红字提醒；没开备份时还必须勾选确认才能开始。"""
        from utils.svn_status import normalize_key

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "src" / "503094"
            target = root / "svn" / "503094"
            relative = "NW/attack/attack_001.png"
            for base, data in ((source, b"new"), (target, b"old")):
                (base / relative).parent.mkdir(parents=True)
                (base / relative).write_bytes(data)
            changes = {normalize_key(target / relative): "已修改未提交"}
            action_map = {relative: "NW/attack"}

            # 开着备份：只提醒，不拦
            with_backup = TransferPreviewDialog(
                str(source), str(target), [relative], action_map,
                backup_enabled=True, backup_dir=str(root / "bk"), svn_changes=changes,
            )
            self.assertIn("SVN", with_backup.tree.topLevelItem(0).child(0).text(2))
            self.assertFalse(with_backup.svn_warning_label.isHidden())
            self.assertIn("可以找回", with_backup.svn_warning_label.text())
            self.assertTrue(with_backup.svn_confirm_checkbox.isHidden())
            self.assertTrue(with_backup.confirm_button.isEnabled())

            # 没开备份：必须勾选「我已确认可以覆盖」
            no_backup = TransferPreviewDialog(
                str(source), str(target), [relative], action_map, backup_enabled=False, svn_changes=changes,
            )
            self.assertIn("无法找回", no_backup.svn_warning_label.text())
            self.assertFalse(no_backup.svn_confirm_checkbox.isHidden())
            self.assertFalse(no_backup.confirm_button.isEnabled())
            no_backup.svn_confirm_checkbox.setChecked(True)
            self.assertTrue(no_backup.confirm_button.isEnabled())
            # 取消勾选这个文件：提醒和确认框都消失
            no_backup.tree.topLevelItem(0).child(0).setCheckState(0, Qt.Unchecked)
            self.assertTrue(no_backup.svn_warning_label.isHidden())
            self.assertTrue(no_backup.svn_confirm_checkbox.isHidden())

            # 检查被跳过：灰字说明原因，不影响开始传输
            skipped = TransferPreviewDialog(
                str(source), str(target), [relative], action_map, svn_note="未检测到 SVN 命令行工具，已跳过本地修改检查",
            )
            self.assertFalse(skipped.svn_note_label.isHidden())
            self.assertIn("未检测到", skipped.svn_note_label.text())
            self.assertTrue(skipped.svn_warning_label.isHidden())
            self.assertTrue(skipped.confirm_button.isEnabled())
            for dialog in (with_backup, no_backup, skipped):
                self._dispose(dialog)

    def test_disabled_transfer_button_looks_grey_and_explains_why(self) -> None:
        """真实渲染测试：没选文件时「传输预览并开始」要显示成灰色，并在提示里说明原因。

        以前禁用后仍是蓝色，看起来能点，点了却没反应。
        """
        window = MainWindow()
        window.resize(1440, 900)
        window.show()
        self.app.processEvents()
        panel = window.transfer_panel
        button = panel.transfer_button

        def edge_color():
            """取按钮左侧内边距里的一个像素（避开中间的文字）。"""
            image = button.grab().toImage()
            ratio = image.devicePixelRatio() or 1.0
            return image.pixelColor(int(4 * ratio), image.height() // 2)

        # 没选任何文件：不可点，而且不是蓝色（蓝色 #1769aa 的蓝分量比红分量高很多）
        panel.set_selection_summary(0, 0, 0)
        self.app.processEvents()
        self.assertFalse(button.isEnabled())
        grey = edge_color()
        self.assertLess(grey.blue() - grey.red(), 40, f"禁用时仍偏蓝: {grey.name()}")
        self.assertIn("请先在左侧勾选", button.toolTip())

        # 选了文件：可点，恢复蓝色
        panel.set_selection_summary(1, 3, 1024)
        self.app.processEvents()
        self.assertTrue(button.isEnabled())
        blue = edge_color()
        self.assertGreater(blue.blue() - blue.red(), 80, f"可点时不是蓝色: {blue.name()}")
        self._dispose(window)

    def _drag_header_edge(self, view, column: int, dx: int) -> int:
        """用真实的鼠标事件（按下 → 移动 → 松开）拖动某一列的右边分隔线，返回拖完后的列宽。

        以前的测试只用代码直接改列宽，测不出「鼠标拖不动」的问题，所以这里模拟真实的鼠标操作。
        """
        from PySide6.QtCore import QPointF
        from PySide6.QtGui import QMouseEvent
        from PySide6.QtWidgets import QStyle

        header = view.header()
        viewport = header.viewport()
        # 诊断信息：当前界面风格，以及分隔线左右多少像素内按下鼠标才算「按在分隔线上」
        grip = header.style().pixelMetric(QStyle.PM_HeaderGripMargin, None, header)
        print(f"[表头诊断] 界面风格={QApplication.style().name()} 分隔线可拖范围={grip}px")
        # 按在这一列右边线往左 2 像素的位置
        x = header.sectionViewportPosition(column) + header.sectionSize(column) - 2
        y = header.height() // 2

        def send(kind, px, button, buttons) -> None:
            local = QPointF(px, y)
            global_pos = QPointF(viewport.mapToGlobal(local.toPoint()))
            QApplication.sendEvent(viewport, QMouseEvent(kind, local, global_pos, button, buttons, Qt.NoModifier))

        send(QEvent.MouseButtonPress, x, Qt.LeftButton, Qt.LeftButton)
        for step in range(1, 5):  # 分 4 小步往右移，更像真人拖动
            send(QEvent.MouseMove, x + dx * step // 4, Qt.NoButton, Qt.LeftButton)
        send(QEvent.MouseButtonRelease, x + dx, Qt.LeftButton, Qt.NoButton)
        self.app.processEvents()
        return view.columnWidth(column)

    def test_transfer_preview_status_column_fits_text_and_drags_wider(self) -> None:
        """确认窗口：「状态」列自动放得下 SVN 提示文字，而且能用鼠标拖宽。"""
        from PySide6.QtGui import QFont, QFontMetrics

        from utils.svn_status import normalize_key

        settings = create_app_settings()
        settings.remove("transferPreview/columnWidths")  # 从默认列宽开始测
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "src" / "503094"
            target = root / "svn" / "503094"
            relative = "SE/attack/0017.png"
            for base, data in ((source, b"new"), (target, b"old")):
                (base / relative).parent.mkdir(parents=True)
                (base / relative).write_bytes(data)
            dialog = TransferPreviewDialog(
                str(source), str(target), [relative], {relative: "SE/attack"},
                backup_enabled=True, backup_dir=str(root / "bk"),
                svn_changes={normalize_key(target / relative): "已修改未提交"},
            )
            dialog.resize(1040, 620)
            dialog.show()
            self.app.processEvents()

            status = dialog.tree.topLevelItem(0).child(0)
            self.assertIn("⚠SVN未提交", status.text(2))
            bold = QFont(dialog.tree.font())
            bold.setBold(True)
            # 列宽至少要放得下这段加粗的文字
            self.assertGreaterEqual(dialog.tree.columnWidth(2), QFontMetrics(bold).horizontalAdvance(status.text(2)))

            before = dialog.tree.columnWidth(2)
            after = self._drag_header_edge(dialog.tree, 2, 80)
            self.assertGreaterEqual(after, before + 60, f"鼠标拖不动「状态」列：拖前 {before}px，拖后 {after}px")
            self._dispose(dialog)
        settings.remove("transferPreview/columnWidths")

    def test_action_list_status_column_can_be_dragged_wider(self) -> None:
        """主界面动作清单：朝向、动作、状态、变化、大小列都能用鼠标拖宽，且互不反向挤压。"""
        panel = ActionDiffPanel()
        panel.populate(
            [
                self._make_direction_action("SE", "attack", "different"),
                self._make_direction_action("NW", "idle", "only_right"),
            ]
        )
        # 朝向/动作结构默认展示二维矩阵，这里手动切回列表来测试树形列表的表头拖动
        panel.set_view_mode("list")
        panel.filter_buttons["all"].click()
        panel.resize(640, 420)
        panel.show()
        self.app.processEvents()
        header = panel.view.header()
        for column in (2, 3, 4, 5, 6):
            self.assertEqual(header.sectionResizeMode(column), QHeaderView.Interactive)
        action_before = panel.view.columnWidth(3)
        action_after = self._drag_header_edge(panel.view, 3, 60)
        self.assertGreaterEqual(action_after, action_before + 40, f"鼠标拖不动清单「动作」列：拖前 {action_before}px，拖后 {action_after}px")

        before = panel.view.columnWidth(4)
        after = self._drag_header_edge(panel.view, 4, 60)
        self.assertGreaterEqual(after, before + 40, f"鼠标拖不动清单「状态」列：拖前 {before}px，拖后 {after}px")
        self.assertEqual(panel.view.columnWidth(3), action_after, "拖宽「状态」列时不应反向压缩「动作」列")
        self._dispose(panel)

    def test_selection_is_stored_once_and_shared(self) -> None:
        """勾选状态只有一份：控制器的 AppState 和动作清单用的是同一个仓库，清空界面后也不变。"""
        controller = MainController()
        panel = controller.action_diff_panel
        self.assertIs(controller.state.selection, panel.selection)

        actions = [
            self._make_direction_action("SE", "attack", "different"),
            self._make_direction_action("NW", "idle", "only_left"),
            self._make_direction_action("N", "run", "same"),
        ]
        controller.state.action_items = actions
        panel.populate(actions)
        panel.select_changed()
        expected = {"SE/attack/attack_001.png", "NW/idle/idle_001.png"}
        # 在清单里勾，控制器那边立刻就能看到（不需要等信号同步）
        self.assertEqual(controller.state.selected_file_paths, expected)
        self.assertIn("2 个文件", controller.transfer_panel.selection_label.text())

        # 不能传输的「已一致」文件，就算硬塞进去也不会被勾上
        controller.state.selected_file_paths = expected | {"N/run/run_001.png"}
        self.assertEqual(panel.selected_paths, expected)

        controller.clear_all_lists()
        self.assertIs(controller.state.selection, panel.selection)
        self.assertEqual(controller.state.selected_file_paths, set())
        self._dispose(controller)

    def test_target_guard_is_split_out_of_controller(self) -> None:
        """目标目录防错已拆到 controllers/target_guard.py：控制器里只留调用，不再有那几个方法。"""
        from controllers.target_guard import TargetGuard

        controller = MainController()
        self.assertIsInstance(controller.target_guard, TargetGuard)
        for old_name in ("_auto_match_target", "_update_target_name_check", "_apply_target_suggestion"):
            self.assertFalse(hasattr(controller, old_name), f"控制器里还有 {old_name}")
        # 清空界面会换掉 controller.state；防错模块每次现取 state，所以清空后照样能用
        controller.clear_all_lists()
        self.assertIsNone(controller.target_guard.name_mismatch())
        self._dispose(controller)

    def test_transfer_coordinator_is_split_out_of_controller(self) -> None:
        """传输协调已拆出，清空界面后仍通过宿主读取最新 state。"""
        from controllers.transfer_coordinator import TransferCoordinator

        controller = MainController()
        self.assertIsInstance(controller.transfer_coordinator, TransferCoordinator)
        for old_name in ("_on_job_completed", "_check_svn_local_changes"):
            self.assertFalse(hasattr(controller, old_name), f"控制器里还有 {old_name}")
        controller.clear_all_lists()
        self.assertEqual(controller.transfer_coordinator._build_transfer_metadata(), ({}, {}))
        self._dispose(controller)

    def test_transfer_coordinator_lives_in_controller_thread(self) -> None:
        """协调器必须住在主线程，防止传输回调跑到后台线程导致崩溃。"""
        from PySide6.QtCore import QObject
        from controllers.transfer_coordinator import TransferCoordinator

        controller = MainController()
        self.assertIsInstance(controller.transfer_coordinator, QObject)
        self.assertIsInstance(controller.transfer_coordinator, TransferCoordinator)
        self.assertIs(controller.transfer_coordinator.thread(), controller.thread())
        self._dispose(controller)

    def test_scan_coordinator_is_split_out_of_controller(self) -> None:
        """扫描协调已拆出，清空界面后仍通过宿主读取最新 state。"""
        from controllers.scan_coordinator import ScanCoordinator

        controller = MainController()
        self.assertIsInstance(controller.scan_coordinator, ScanCoordinator)
        for old_name in ("_on_compare_finished", "_on_preview_finished", "load_previews", "_update_direction_context"):
            self.assertFalse(hasattr(controller, old_name), f"控制器里还有 {old_name}")
        controller.clear_all_lists()
        self.assertFalse(controller.scan_coordinator._is_same_directory())
        self._dispose(controller)

    def test_scan_coordinator_lives_in_controller_thread(self) -> None:
        """扫描协调器必须住在主线程，防止扫描/预览回调跑到后台线程导致崩溃。"""
        from PySide6.QtCore import QObject
        from controllers.scan_coordinator import ScanCoordinator

        controller = MainController()
        self.assertIsInstance(controller.scan_coordinator, QObject)
        self.assertIsInstance(controller.scan_coordinator, ScanCoordinator)
        self.assertIs(controller.scan_coordinator.thread(), controller.thread())
        self._dispose(controller)

    def test_path_presets_and_backup_settings_are_split_out_of_controller(self) -> None:
        """常用/最近目录与备份设置已拆出，清空界面后仍通过宿主读取最新 state。"""
        from controllers.backup_settings import BackupSettings
        from controllers.path_presets import PathPresets

        controller = MainController()
        self.assertIsInstance(controller.path_presets, PathPresets)
        self.assertIsInstance(controller.backup_settings, BackupSettings)
        for old_name in ("_restore_recent_paths", "_restore_backup_config", "_open_backup_dir", "toggle_pin_current_target"):
            self.assertFalse(hasattr(controller, old_name), f"控制器里还有 {old_name}")
        controller.clear_all_lists()
        controller.path_presets._refresh_recent_menus()
        self.assertEqual(controller.state.left_root_path, "")
        self._dispose(controller)

    def test_main_controller_composes_main_window_instead_of_inheriting(self) -> None:
        """2-3e：主控制器改为组合 MainWindow，协调器仍在主线程且关闭守卫有效。"""
        controller = MainController()
        self.assertNotIsInstance(controller, MainWindow)
        self.assertIsInstance(controller.window, MainWindow)
        self.assertIs(controller.source_target_bar, controller.window.source_target_bar)
        self.assertIs(controller.scan_coordinator.thread(), controller.thread())
        self.assertIs(controller.transfer_coordinator.thread(), controller.thread())

        class _DummyRunningThread:
            @staticmethod
            def isRunning() -> bool:
                return True

        controller._active_threads.append(_DummyRunningThread())  # type: ignore[arg-type]
        try:
            with patch.object(QMessageBox, "question", return_value=QMessageBox.No) as mock_question:
                closed = controller.window.close()
        finally:
            controller._active_threads.clear()

        self.assertFalse(closed)
        self.assertEqual(mock_question.call_count, 1)
        self.assertIs(mock_question.call_args.args[0], controller.window)
        self._dispose(controller)

    def test_jump_to_action_relaxes_filter_and_selects_row(self) -> None:
        actions = [
            self._make_direction_action("NW", "idle", "different"),
            self._make_direction_action("SE", "idle", "same"),
        ]
        panel = ActionDiffPanel()
        received: list[str] = []
        relaxed: list[str] = []
        panel.action_selected.connect(received.append)
        panel.jump_filter_relaxed.connect(relaxed.append)
        panel.populate(actions)  # 默认「待更新」过滤：SE/idle 被隐藏
        received.clear()

        self.assertTrue(panel.jump_to_action("SE/idle"))
        self.assertEqual(received, ["SE/idle"])
        self.assertEqual(relaxed, ["SE/idle"])
        self.assertEqual(panel.proxy.status_filter, "all")
        self.assertTrue(panel.filter_buttons["all"].isChecked())

        # casefold 定位；重复跳转同一行不重复发信号
        self.assertTrue(panel.jump_to_action("se/idle"))
        self.assertEqual(received, ["SE/idle"])
        self.assertEqual(relaxed, ["SE/idle"])

        self.assertFalse(panel.jump_to_action("N/idle"))
        self._dispose(panel)

    def test_status_filter_hides_same_action_despite_placeholder_row(self) -> None:
        panel = ActionDiffPanel()
        panel.populate(
            [
                self._make_direction_action("NW", "idle", "different"),
                self._make_direction_action("SE", "idle", "same"),
            ]
        )

        # 「待更新」过滤下 SE/idle 必须隐藏（占位子行不再无条件放行）
        self.assertEqual(panel.proxy.rowCount(), 1)

        # 父动作可见时，其文件子行正常显示
        panel.view.expand(panel.proxy.index(0, 0))
        self.assertEqual(panel.proxy.rowCount(panel.proxy.index(0, 0)), 1)

        panel._apply_status_filter("all")
        self.assertEqual(panel.proxy.rowCount(), 2)
        self._dispose(panel)

    def test_identical_actions_stay_visible_and_select_first(self) -> None:
        """两侧目录相同（全部「已一致」）时清单不能空，否则预览区没动作可选。"""
        actions = [
            self._make_direction_action("SE", "idle", "same"),
            self._make_direction_action("N", "block", "same"),
        ]
        panel = ActionDiffPanel()
        received: list[str] = []
        panel.action_selected.connect(received.append)
        panel.populate(actions)

        self.assertEqual(panel.proxy.rowCount(), 2)
        self.assertEqual(panel.proxy.status_filter, "all")
        self.assertTrue(panel.filter_buttons["all"].isChecked())
        self.assertEqual(received, ["SE/idle"])
        self.assertTrue(panel._auto_relaxed)
        self._dispose(panel)

    def test_auto_relaxed_filter_restores_transfer_when_changes_appear(self) -> None:
        """自动放宽只是兜底：重新扫描出现待更新时切回「待更新」过滤。"""
        panel = ActionDiffPanel()
        panel.populate([self._make_direction_action("SE", "idle", "same")])
        self.assertEqual(panel.proxy.status_filter, "all")

        panel.populate(
            [
                self._make_direction_action("SE", "idle", "different"),
                self._make_direction_action("N", "block", "same"),
            ]
        )

        self.assertEqual(panel.proxy.status_filter, "transfer")
        self.assertEqual(panel.proxy.rowCount(), 1)
        self.assertFalse(panel._auto_relaxed)
        self._dispose(panel)

    def test_rescan_keeps_current_action_selected(self) -> None:
        """刷新后停在原动作上，预览才会跟着重新加载，而不是悄悄跳回第一行。"""
        actions = [
            self._make_direction_action("SE", "idle", "different"),
            self._make_direction_action("N", "block", "different"),
        ]
        panel = ActionDiffPanel()
        received: list[str] = []
        panel.action_selected.connect(received.append)
        panel.populate(actions)
        panel.view.setCurrentIndex(panel.proxy.index(1, 0))
        self.assertEqual(received[-1], "N/block")

        received.clear()
        panel.populate(actions)
        self.assertEqual(received, ["N/block"])
        self._dispose(panel)

    def test_direction_and_action_buttons_unstick_when_nothing_transferable(self) -> None:
        actions = [
            self._make_direction_action("SE", "idle", "same"),
            self._make_direction_action("N", "block", "same"),
        ]
        panel = ActionDiffPanel()
        panel.populate(actions)
        direction_buttons = [
            panel.direction_buttons_layout.itemAt(index).widget()
            for index in range(panel.direction_buttons_layout.count())
        ]
        action_buttons = [
            panel.action_buttons_layout.itemAt(index).widget()
            for index in range(panel.action_buttons_layout.count())
        ]

        # 全部已一致（无可传输文件）：点击不应把按钮留在 checked 视觉态
        direction_buttons[0].click()
        action_buttons[0].click()
        self.assertFalse(direction_buttons[0].isChecked())
        self.assertFalse(action_buttons[0].isChecked())
        self.assertEqual(panel.selected_paths, set())
        self._dispose(panel)

    def test_matrix_auto_activates_for_directions_and_falls_back_otherwise(self) -> None:
        """3-1：朝向/动作结构默认进入二维矩阵并标明「只影响显示」；非朝向目录和 UI 模式退回列表。"""
        panel = ActionDiffPanel()
        panel.show()
        panel.populate(
            [
                self._make_direction_action("SE", "attack", "different"),
                self._make_direction_action("NW", "idle", "only_left"),
                self._make_direction_action("E", "run", "different"),
            ]
        )
        self.app.processEvents()
        self.assertEqual(panel.view_mode, "matrix")
        self.assertTrue(panel.view_mode_buttons["matrix"].isVisibleTo(panel))
        self.assertTrue(panel.view_mode_buttons["list"].isVisibleTo(panel))
        self.assertIn("只影响显示", panel.filter_hint_label.text())
        self.assertEqual(panel.title_label.text(), "动作差异矩阵")
        self.assertEqual(panel.matrix_view.row_names(), ["attack", "idle", "run"])
        self.assertEqual(panel.matrix_view.column_directions(), ["E", "NW", "SE"])

        # UI 资源模式自动退回列表并隐藏矩阵切换按钮
        panel.set_ui_mode(True)
        self.assertEqual(panel.view_mode, "list")
        self.assertFalse(panel.view_mode_buttons["matrix"].isVisibleTo(panel))
        panel.set_ui_mode(False)
        self.assertEqual(panel.view_mode, "matrix")

        # 非朝向目录（player）自动退回列表
        panel.populate([self._make_direction_action("player", "idle", "different")])
        self.assertEqual(panel.view_mode, "list")
        self.assertFalse(panel.view_mode_buttons["matrix"].isVisibleTo(panel))
        self._dispose(panel)

    def test_matrix_cell_click_switches_preview_without_changing_selection(self) -> None:
        """3-1：点矩阵格子主体只切换预览，点复选框才改动传输勾选。"""
        panel = ActionDiffPanel()
        panel.show()
        panel.populate(
            [
                self._make_direction_action("SE", "attack", "different"),
                self._make_direction_action("NW", "idle", "different"),
            ]
        )
        self.app.processEvents()
        received: list[str] = []
        panel.action_selected.connect(received.append)

        idle_cell = panel.matrix_view.cell_widget("idle", "NW")
        attack_cell = panel.matrix_view.cell_widget("attack", "SE")
        self.assertIsNotNone(idle_cell)
        self.assertIsNotNone(attack_cell)
        assert idle_cell is not None and attack_cell is not None

        QTest.mouseClick(idle_cell, Qt.LeftButton)
        self.assertEqual(received, ["NW/idle"])
        self.assertTrue(idle_cell._is_current)
        self.assertFalse(attack_cell._is_current)
        self.assertEqual(panel.selected_paths, set())

        # 只勾复选框，才会把 NW/idle 放进待传仓库
        idle_cell.checkbox.click()
        self.assertEqual(panel.selected_paths, {"NW/idle/idle_001.png"})
        self.assertTrue(idle_cell.checkbox.isChecked())
        self._dispose(panel)

    def test_matrix_headers_toggle_rows_columns_with_tristate(self) -> None:
        """3-1：行头（按动作）和列头（按朝向）联动三态勾选，缺朝向格画成虚线空格。"""
        from models.selection_store import ALL, NONE, PARTIAL

        panel = ActionDiffPanel()
        panel.populate(
            [
                self._make_direction_action("SE", "attack", "different"),
                self._make_direction_action("NW", "attack", "only_left"),
                self._make_direction_action("SE", "idle", "different"),
                self._make_direction_action("E", "idle", "same"),
            ]
        )
        panel.filter_buttons["all"].click()

        missing_cell = panel.matrix_view.cell_widget("idle", "NW")
        self.assertIsNotNone(missing_cell)
        assert missing_cell is not None
        self.assertIsNone(missing_cell.action_item)
        self.assertEqual(missing_cell.badge_label.text(), "—")

        # 整行勾选 attack（SE + NW）
        panel.matrix_view.toggle_row("attack")
        self.assertEqual(
            panel.selected_paths,
            {"SE/attack/attack_001.png", "NW/attack/attack_001.png"},
        )
        self.assertEqual(panel.matrix_view.row_check_state("attack"), ALL)
        self.assertEqual(panel.matrix_view.column_check_state("SE"), PARTIAL)

        # 点 SE 列头：先补全 SE 下未勾选的 SE/idle，再点一次取消全部 SE/*
        panel.matrix_view.toggle_column("SE")
        self.assertEqual(
            panel.selected_paths,
            {"SE/attack/attack_001.png", "NW/attack/attack_001.png", "SE/idle/idle_001.png"},
        )
        self.assertEqual(panel.matrix_view.column_check_state("SE"), ALL)

        panel.matrix_view.toggle_column("SE")
        self.assertEqual(panel.selected_paths, {"NW/attack/attack_001.png"})
        self.assertEqual(panel.matrix_view.column_check_state("SE"), NONE)
        self.assertEqual(panel.matrix_view.row_check_state("attack"), PARTIAL)
        self._dispose(panel)

    def test_matrix_double_click_opens_drawer_and_partial_file_uncheck(self) -> None:
        """3-1：双击格子就地展开文件明细抽屉，取消 1 帧后格子与行头变为半选。"""
        from models.selection_store import PARTIAL

        diffs = [
            FileDiffItem("SE/attack/a_001.png", "a_001.png", "different", "src1", "dst1", 100),
            FileDiffItem("SE/attack/a_002.png", "a_002.png", "only_left", "src2", None, 200),
        ]
        action = ActionDiffItem("SE/attack", "attack", "SE/attack", "different", None, None, diffs)
        panel = ActionDiffPanel()
        panel.show()
        panel.populate([action])
        self.app.processEvents()

        cell = panel.matrix_view.cell_widget("attack", "SE")
        self.assertIsNotNone(cell)
        assert cell is not None
        cell.checkbox.click()
        self.assertEqual(len(panel.selected_paths), 2)

        QTest.mouseDClick(cell, Qt.LeftButton)
        self.app.processEvents()
        drawer = panel.matrix_view.file_drawer
        self.assertTrue(drawer.isVisibleTo(panel))
        self.assertEqual(drawer.tree.topLevelItemCount(), 2)

        # 在明细抽屉里取消第 2 个文件
        drawer.tree.topLevelItem(1).setCheckState(0, Qt.Unchecked)
        self.assertEqual(panel.selected_paths, {"SE/attack/a_001.png"})
        self.assertEqual(cell.checkbox.checkState(), Qt.PartiallyChecked)
        self.assertEqual(panel.matrix_view.row_check_state("attack"), PARTIAL)
        self._dispose(panel)

    def test_matrix_filters_preserve_selection_and_jump_highlights_cell(self) -> None:
        """3-1：胶囊筛选与搜索只影响矩阵显示、不改动勾选；罗盘跳转自动放宽筛选并高亮格子。"""
        panel = ActionDiffPanel()
        panel.populate(
            [
                self._make_direction_action("NW", "attack", "different"),
                self._make_direction_action("SE", "idle", "only_left"),
                self._make_direction_action("E", "idle", "same"),
            ]
        )
        panel.matrix_view.toggle_row("attack")
        saved_selection = set(panel.selected_paths)
        self.assertEqual(saved_selection, {"NW/attack/attack_001.png"})

        # 按关键词与「仅新增」筛选显示：attack 被过滤掉，但勾选必须丝毫不变
        panel.search_edit.setText("idle")
        self.assertEqual(panel.matrix_view.row_names(), ["idle"])
        self.assertEqual(panel.matrix_view.visible_action_count(), 1)
        self.assertEqual(panel.selected_paths, saved_selection)

        panel.filter_buttons["only_left"].click()
        self.assertEqual(panel.matrix_view.visible_action_count(), 1)
        self.assertEqual(panel.selected_paths, saved_selection)

        # 跳转到被状态筛选隐藏的「已一致」E/idle：自动放宽状态过滤为「全部」并高亮格子
        self.assertTrue(panel.jump_to_action("E/idle"))
        self.assertEqual(panel.proxy.status_filter, "all")
        e_idle_cell = panel.matrix_view.cell_widget("idle", "E")
        self.assertIsNotNone(e_idle_cell)
        assert e_idle_cell is not None
        self.assertTrue(e_idle_cell._is_current)

        # 再跳转到被搜索词 "idle" 隐藏的 NW/attack：自动清空搜索词并高亮该格子
        self.assertTrue(panel.jump_to_action("NW/attack"))
        self.assertEqual(panel.search_edit.text(), "")
        nw_attack_cell = panel.matrix_view.cell_widget("attack", "NW")
        self.assertIsNotNone(nw_attack_cell)
        assert nw_attack_cell is not None
        self.assertTrue(nw_attack_cell._is_current)
        self._dispose(panel)

    def test_matrix_view_switch_preserves_state_and_no_button_clipping_at_minimum_size(self) -> None:
        """3-1：最小窗口尺寸下矩阵视图与胶囊筛选无文字裁切，矩阵/列表切换保持选中和当前动作。"""
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            src = root / "src"
            dst = root / "dst"
            for d, a in [("E", "run"), ("N", "idle"), ("NW", "block"), ("S", "hurt"), ("SE", "attack")]:
                (src / d / a).mkdir(parents=True)
                (dst / d / a).mkdir(parents=True)
                Image.new("RGB", (8, 8), "red").save(src / d / a / f"{a}_001.png")
                Image.new("RGB", (8, 8), "blue").save(dst / d / a / f"{a}_001.png")

            controller = MainController()
            controller.resize(controller.minimumSize())
            controller.window.show()
            controller.on_paths_changed(str(src), str(dst))
            self._wait_until(lambda: not controller._scan_in_progress, timeout=10.0)
            self.app.processEvents()

            panel = controller.action_diff_panel
            self.assertEqual(panel.view_mode, "matrix")
            clipped: list[str] = []
            for button in controller.findChildren(QAbstractButton):
                if not button.isVisible() or not button.text():
                    continue
                hint = button.sizeHint()
                if button.width() + 1 < hint.width() or button.height() + 1 < hint.height():
                    clipped.append(
                        f"{button.text()}({button.width()}×{button.height()} < {hint.width()}×{hint.height()})"
                    )
            self.assertFalse(clipped, f"矩阵模式下 1280×720 存在按钮文字裁切: {clipped}")

            # 勾选 SE/attack 并切到列表、再切回矩阵：勾选和当前预览动作不变
            panel.matrix_view.toggle_column("SE")
            self.assertEqual(controller.state.selected_file_paths, {"SE/attack/attack_001.png"})
            current_before = controller.state.selected_relative_path
            panel.view_mode_buttons["list"].click()
            self.assertEqual(panel.view_mode, "list")
            self.assertEqual(controller.state.selected_file_paths, {"SE/attack/attack_001.png"})
            self.assertEqual(controller.state.selected_relative_path, current_before)

            panel.view_mode_buttons["matrix"].click()
            self.assertEqual(panel.view_mode, "matrix")
            self.assertEqual(controller.state.selected_file_paths, {"SE/attack/attack_001.png"})
            self._wait_threads_released(controller)
            controller.settings.clear()
            controller.settings.sync()
            self._dispose(controller)

    def test_preview_defaults_to_diff_overlay_and_switches_modes(self) -> None:
        """3-2：预览区默认进入「差异叠加」，可无损切换「并排」与「差异闪烁」。"""
        from models.preview_item import PreviewItem

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            left_png = root / "left.png"
            right_png = root / "right.png"
            img_r = Image.new("RGBA", (48, 48), (40, 40, 40, 255))
            img_r.save(right_png)
            img_l = img_r.copy()
            for x in range(16, 32):
                for y in range(16, 32):
                    img_l.putpixel((x, y), (255, 255, 255, 255))
            img_l.save(left_png)

            panel = PreviewPanel()
            panel.resize(780, 480)
            panel.show()
            self.app.processEvents()

            self.assertEqual(panel.preview_mode, "diff")
            self.assertTrue(panel.diff_overlay_button.isChecked())

            panel.set_preview(
                "left",
                PreviewItem("left", "SE/attack", str(left_png), str(left_png), [str(left_png)], 80, 1, 48, 48, "ready"),
            )
            panel.set_preview(
                "right",
                PreviewItem("right", "SE/attack", str(right_png), str(right_png), [str(right_png)], 80, 1, 48, 48, "ready"),
            )
            self.app.processEvents()

            self.assertEqual(panel.right_preview.role_label.text(), "差异高亮")
            self.assertFalse(panel.right_preview._override_pixmap.isNull())
            self.assertIn("变化", panel.diff_summary_label.text())

            # 切到并排：清除差异叠加层、恢复原图标题；再切到闪烁进入闪烁页
            panel.parallel_button.click()
            self.assertEqual(panel.preview_mode, "parallel")
            self.assertEqual(panel.right_preview.role_label.text(), "目标｜SVN")
            self.assertTrue(panel.right_preview._override_pixmap.isNull())

            panel.blink_button.click()
            self.assertEqual(panel.preview_mode, "blink")
            self.assertEqual(panel.preview_stack.currentIndex(), 1)
            self._dispose(panel)

    def test_frame_timeline_highlights_changed_frames_and_clicks_jump(self) -> None:
        """3-2：帧时间轴把有变化的帧标橙色，点击即跳转到该帧并停住播放。"""
        from models.preview_item import PreviewItem

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            l_dir = root / "left"
            r_dir = root / "right"
            l_dir.mkdir()
            r_dir.mkdir()
            left_frames: list[str] = []
            right_frames: list[str] = []
            for idx in range(1, 5):
                lp = l_dir / f"f_{idx:03d}.png"
                rp = r_dir / f"f_{idx:03d}.png"
                Image.new("RGBA", (32, 32), (60, 60, 60, 255)).save(lp)
                color_r = (220, 40, 40, 255) if idx == 2 else (60, 60, 60, 255)
                Image.new("RGBA", (32, 32), color_r).save(rp)
                left_frames.append(str(lp))
                right_frames.append(str(rp))

            panel = PreviewPanel()
            panel.resize(780, 480)
            panel.show()
            panel.set_preview("left", PreviewItem("left", "SE/attack", str(l_dir), None, left_frames, 80, 4, 32, 32, "ready"))
            panel.set_preview("right", PreviewItem("right", "SE/attack", str(r_dir), None, right_frames, 80, 4, 32, 32, "ready"))
            self.app.processEvents()

            self.assertTrue(panel.timeline_row_widget.isVisibleTo(panel))
            self.assertEqual(panel.frame_timeline.frame_count(), 4)
            self.assertEqual(panel.frame_timeline.changed_indices(), [1])

            # 点击时间轴第 2 帧（index=1）所在的矩形中心
            rect = panel.frame_timeline._segment_rect(1)
            QTest.mouseClick(panel.frame_timeline, Qt.LeftButton, Qt.NoModifier, rect.center())
            self.assertEqual(panel.frame_slider.value(), 1)
            self.assertEqual(panel.frame_label.text(), "2 / 4")
            self.assertFalse(panel._play_timer.isActive())
            self.assertFalse(panel.right_preview._override_pixmap.isNull())
            self._dispose(panel)

    def test_zoom_and_offset_tucked_in_more_menu_and_persist(self) -> None:
        """3-2：缩放和 Y 位移收进「⋯」弹出菜单，主工具条不拥挤且重启仍持久化。"""
        settings = create_app_settings()
        settings.clear()
        settings.sync()

        window = MainWindow()
        window.resize(window.minimumSize())
        window.show()
        self.app.processEvents()

        panel = window.preview_panel
        self.assertIsNotNone(panel.more_button.menu())
        self.assertFalse(panel.zoom_slider.isVisibleTo(window))
        self.assertFalse(panel.offset_slider.isVisibleTo(window))

        panel.zoom_slider.setValue(150)
        panel.offset_slider.setValue(-20)
        self.assertEqual(panel.adjust_summary_label.text(), "150% · Y-20")

        clipped: list[str] = []
        for button in window.findChildren(QAbstractButton):
            if not button.isVisible() or not button.text():
                continue
            hint = button.sizeHint()
            if button.width() + 1 < hint.width() or button.height() + 1 < hint.height():
                clipped.append(f"{button.text()}({button.width()}×{button.height()} < {hint.width()}×{hint.height()})")
        self.assertFalse(clipped, f"1280×720 下存在按钮裁切: {clipped}")

        window.close()
        window.deleteLater()
        self.app.processEvents()

        window2 = MainWindow()
        self.assertEqual(window2.preview_panel.zoom_slider.value(), 150)
        self.assertEqual(window2.preview_panel.offset_slider.value(), -20)
        self.assertEqual(window2.preview_panel.adjust_summary_label.text(), "150% · Y-20")
        self._dispose(window2)
        settings.clear()
        settings.sync()

    def test_top_bar_is_compact_single_row_and_backup_status_lives_in_bottom_bar(self) -> None:
        """3-3：顶部压成紧凑一行，备份开关指示挪到底部且与备份弹窗实时联动。"""
        settings = create_app_settings()
        settings.clear()
        settings.sync()

        controller = MainController()
        controller.resize(1440, 900)
        controller.window.show()
        self.app.processEvents()

        bar = controller.source_target_bar
        self.assertLessEqual(bar.height(), 90)
        self.assertLessEqual(abs(bar.source_field.width() - bar.target_field.width()), 1)
        self.assertTrue(bar.presets_button.isVisible())
        self.assertFalse(bar.backup_bar.isVisibleTo(controller.window))
        self.assertFalse(bar.pinned_target_bar.isVisibleTo(controller.window))

        backup_btn = controller.transfer_panel.backup_status_button
        self.assertTrue(backup_btn.isVisible())
        self.assertEqual(backup_btn.text(), "● 备份:开")

        # 通过弹窗关闭备份开关时，底部按钮状态与文案同步变成「○ 备份:关」
        bar.backup_bar.enabled_checkbox.setChecked(False)
        self.app.processEvents()
        self.assertEqual(backup_btn.text(), "○ 备份:关")
        self.assertFalse(backup_btn.property("backupEnabled"))
        self._dispose(controller)
        settings.clear()
        settings.sync()

    def test_workspace_preset_saves_restores_and_switches_paths_and_mode(self) -> None:
        """3-3：工作预设保存「来源 + 目标 + 模式」并在重启后一键完整切回。"""
        from models.sync_options import SYNC_MODE_AUTO, SYNC_MODE_UI

        settings = create_app_settings()
        settings.clear()
        settings.sync()

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            src_action = root / "src_action"
            dst_action = root / "dst_action"
            src_ui = root / "src_ui"
            dst_ui = root / "dst_ui"
            (src_action / "SE" / "idle").mkdir(parents=True)
            (dst_action / "SE" / "idle").mkdir(parents=True)
            Image.new("RGB", (8, 8), "red").save(src_action / "SE" / "idle" / "idle_001.png")
            Image.new("RGB", (8, 8), "blue").save(dst_action / "SE" / "idle" / "idle_001.png")
            src_ui.mkdir(parents=True)
            dst_ui.mkdir(parents=True)
            Image.new("RGBA", (16, 16), "green").save(src_ui / "icon_a.png")
            Image.new("RGBA", (16, 16), "yellow").save(dst_ui / "icon_a.png")

            first = MainController()
            first.on_paths_changed(str(src_action), str(dst_action))
            self._wait_until(lambda: not first._scan_in_progress, timeout=8.0)
            self.assertTrue(first.path_presets.save_workspace_preset("角色动作"))

            # 切到 UI 模式再保存第二个预设
            first.source_target_bar.mode_ui_button.click()
            self._wait_until(lambda: not first._scan_in_progress, timeout=8.0)
            first.on_paths_changed(str(src_ui), str(dst_ui))
            self._wait_until(lambda: not first._scan_in_progress, timeout=8.0)
            self.assertTrue(first.path_presets.save_workspace_preset("UI图标"))
            self._wait_threads_released(first)
            self._dispose(first)

            # 重启新控制器：预设应自动恢复；一键应用「角色动作」会同时切回动作模式和目录
            second = MainController()
            self.assertEqual([p.name for p in second._workspace_presets], ["角色动作", "UI图标"])
            self.assertEqual(second.state.sync_options.mode, SYNC_MODE_UI)
            action_preset = next(p for p in second._workspace_presets if p.name == "角色动作")
            second.path_presets.apply_workspace_preset(action_preset)
            self._wait_until(lambda: not second._scan_in_progress, timeout=8.0)

            self.assertEqual(second.state.sync_options.mode, SYNC_MODE_AUTO)
            self.assertEqual(second.source_target_bar.paths(), (normalize_path(str(src_action)), normalize_path(str(dst_action))))
            self.assertEqual(second.action_diff_panel.view_mode, "matrix")
            self._wait_threads_released(second)
            second.settings.clear()
            second.settings.sync()
            self._dispose(second)

    def test_matrix_polish_missing_frames_bold_header_and_legend(self) -> None:
        """矩阵细节优化：长动作名加粗行头不裁切、缺帧格子紫色强提醒、六项图例完整不溢出。"""
        from PySide6.QtGui import QFont, QFontMetrics

        diffs = [
            FileDiffItem("SE/ride_idle/r_001.png", "r_001.png", "different", "src1", "dst1", 100),
            FileDiffItem("SE/ride_idle/r_002.png", "r_002.png", "only_right", None, "dst2", 100),
            FileDiffItem("SE/ride_idle/r_003.png", "r_003.png", "only_right", None, "dst3", 100),
        ]
        action = ActionDiffItem("SE/ride_idle", "ride_idle", "SE/ride_idle", "different", None, None, diffs)
        panel = ActionDiffPanel()
        panel.resize(460, 480)
        panel.show()
        panel.populate([action])
        self.app.processEvents()

        matrix = panel.matrix_view
        bold_font = QFont(matrix.row_header.font())
        bold_font.setBold(True)
        bold_w = QFontMetrics(bold_font).horizontalAdvance("ride_idle")
        self.assertGreaterEqual(matrix.row_header.width(), bold_w + 28)

        cell = matrix.cell_widget("ride_idle", "SE")
        self.assertIsNotNone(cell)
        assert cell is not None
        self.assertIn("-2", cell.badge_label.text())
        self.assertEqual(cell._base_fg, "#d7a8f5")
        self.assertIn("来源缺少 2 个文件", cell.toolTip())
        self.assertGreaterEqual(matrix.table.columnWidth(0), 82)

        legend_texts = [chip.text() for chip in matrix.legend_chips]
        self.assertTrue(any("缺帧" in t for t in legend_texts))
        self.assertTrue(any("多出文件" in t for t in legend_texts))
        self._dispose(panel)

    def test_transfer_completion_shows_svn_commit_button_and_launches_or_copies(self) -> None:
        """4-1：传输完成后展示「SVN 提交这 N 个文件…」，点击调起 TortoiseSVN 或复制到剪贴板。"""
        from utils.svn_status import SvnCommitLaunchResult

        settings = create_app_settings()
        settings.clear()
        settings.sync()

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            src = root / "src"
            dst = root / "dst"
            (src / "SE" / "attack").mkdir(parents=True)
            (dst / "SE" / "attack").mkdir(parents=True)
            Image.new("RGBA", (16, 16), "red").save(src / "SE" / "attack" / "a_001.png")
            Image.new("RGBA", (16, 16), "blue").save(dst / "SE" / "attack" / "a_001.png")

            controller = MainController()
            try:
                controller.history_store.clear()
                controller.resize(controller.minimumSize())
                controller.window.show()
                controller.on_paths_changed(str(src), str(dst))
                self._wait_until(
                    lambda: not controller._scan_in_progress and not controller._active_threads,
                    timeout=8.0,
                )

                controller.action_diff_panel.select_changed()
                controller.source_target_bar.set_backup_config(False, "")
                controller._start_transfer(sorted(controller.state.selected_file_paths))
                # 等待传输及随后的自动复扫（全部变为已一致）完全落定，再测按钮与清空逻辑
                self._wait_until(
                    lambda: (
                        not controller._transfer_in_progress
                        and not controller._scan_in_progress
                        and not controller._active_threads
                        and not controller.state.selected_file_paths
                        and controller.action_diff_panel._auto_relaxed
                    ),
                    timeout=8.0,
                )
                self.app.processEvents()

                commit_btn = controller.transfer_panel.svn_commit_button
                self.assertTrue(commit_btn.isVisible())
                self.assertEqual(commit_btn.text(), "SVN 提交这 1 个文件…")

                clipped: list[str] = []
                for button in controller.findChildren(QAbstractButton):
                    if not button.isVisible() or not button.text():
                        continue
                    hint = button.sizeHint()
                    if button.width() + 1 < hint.width() or button.height() + 1 < hint.height():
                        clipped.append(
                            f"{button.text()}({button.width()}×{button.height()} < {hint.width()}×{hint.height()})"
                        )
                self.assertFalse(clipped, f"含 SVN 提交按钮时 1280×720 存在裁切: {clipped}")

                expected_target = str(dst / "SE" / "attack" / "a_001.png")
                with patch(
                    "controllers.transfer_coordinator.launch_tortoise_commit",
                    return_value=SvnCommitLaunchResult(True, False, "已打开 TortoiseSVN 提交窗口", 1),
                ) as mock_launch:
                    commit_btn.click()
                self.assertEqual(mock_launch.call_count, 1)
                self.assertEqual([Path(p) for p in mock_launch.call_args.args[0]], [Path(expected_target)])

                # 兜底分支：找不到 TortoiseSVN 时自动把路径写入剪贴板
                with patch(
                    "controllers.transfer_coordinator.launch_tortoise_commit",
                    return_value=SvnCommitLaunchResult(False, True, "未检测到 TortoiseSVN，已复制路径", 1),
                ):
                    commit_btn.click()
                self.assertEqual(Path(QApplication.clipboard().text().strip()), Path(expected_target))

                controller.clear_all_lists()
                self.assertFalse(commit_btn.isVisible())
            finally:
                self._wait_threads_released(controller)
                controller.settings.clear()
                controller.settings.sync()
                self._dispose(controller)

    def test_transfer_records_history_and_dialog_rolls_back_to_original_files(self) -> None:
        """4-2：传输完成写入历史并保留备份 zip，打开历史弹窗可无裁切展示并一键回滚。"""
        settings = create_app_settings()
        settings.clear()
        settings.sync()

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            src = root / "src"
            dst = root / "dst"
            backup_dir = root / "backups"
            (src / "SE" / "attack").mkdir(parents=True)
            (dst / "SE" / "attack").mkdir(parents=True)

            old_target_file = dst / "SE" / "attack" / "a_001.png"
            Image.new("RGBA", (16, 16), "blue").save(old_target_file)
            old_bytes = old_target_file.read_bytes()

            Image.new("RGBA", (16, 16), "red").save(src / "SE" / "attack" / "a_001.png")
            Image.new("RGBA", (16, 16), "green").save(src / "SE" / "attack" / "a_002.png")
            new_bytes = (src / "SE" / "attack" / "a_001.png").read_bytes()

            controller = MainController()
            try:
                controller.history_store.clear()
                controller.resize(controller.minimumSize())
                controller.window.show()
                controller.source_target_bar.set_backup_config(True, str(backup_dir))
                controller.on_paths_changed(str(src), str(dst))
                self._wait_until(
                    lambda: not controller._scan_in_progress and not controller._active_threads,
                    timeout=8.0,
                )

                controller.action_diff_panel.select_visible()
                controller._start_transfer(sorted(controller.state.selected_file_paths))
                self._wait_until(
                    lambda: (
                        not controller._transfer_in_progress
                        and not controller._scan_in_progress
                        and not controller._active_threads
                        and not controller.state.selected_file_paths
                        and controller.action_diff_panel._auto_relaxed
                    ),
                    timeout=8.0,
                )
                self.app.processEvents()

                self.assertEqual(old_target_file.read_bytes(), new_bytes)
                self.assertTrue((dst / "SE" / "attack" / "a_002.png").is_file())

                entries = controller.history_store.load()
                self.assertEqual(len(entries), 1)
                entry = entries[0]
                self.assertEqual(entry.overwritten_files, ("SE/attack/a_001.png",))
                self.assertEqual(entry.added_files, ("SE/attack/a_002.png",))
                self.assertTrue(Path(entry.backup_zip).is_file())

                dialog = TransferHistoryDialog(
                    history_store=controller.history_store,
                    current_target_root=str(dst),
                    parent=controller.window,
                )
                try:
                    dialog.resize(dialog.minimumSize())
                    dialog.show()
                    self.app.processEvents()

                    self.assertEqual(dialog.history_tree.topLevelItemCount(), 1)
                    self.assertEqual(dialog.files_tree.topLevelItemCount(), 2)
                    self.assertTrue(dialog.rollback_button.isEnabled())
                    self.assertTrue(dialog.remove_added_checkbox.isVisible())
                    self.assertFalse(dialog.remove_added_checkbox.isChecked())

                    clipped: list[str] = []
                    for button in dialog.findChildren(QAbstractButton):
                        if not button.isVisible() or not button.text():
                            continue
                        hint = button.sizeHint()
                        if button.width() + 1 < hint.width() or button.height() + 1 < hint.height():
                            clipped.append(
                                f"{button.text()}({button.width()}×{button.height()} < {hint.width()}×{hint.height()})"
                            )
                    self.assertFalse(clipped, f"传输历史弹窗在最小尺寸下存在按钮裁切: {clipped}")

                    dialog.remove_added_checkbox.setChecked(True)
                    with patch(
                        "views.transfer_history_dialog.QMessageBox.question",
                        return_value=QMessageBox.Yes,
                    ), patch("views.transfer_history_dialog.QMessageBox.information"):
                        dialog.rollback_button.click()

                    self.assertEqual(old_target_file.read_bytes(), old_bytes)
                    self.assertFalse((dst / "SE" / "attack" / "a_002.png").exists())
                    self.assertTrue(Path(entry.backup_zip).is_file())
                    self.assertIn(normalize_path(str(dst)), dialog.rolled_back_targets)
                    updated_entries = controller.history_store.load()
                    self.assertTrue(bool(updated_entries[0].rolled_back_at))
                finally:
                    self._dispose(dialog)
            finally:
                self._wait_threads_released(controller)
                controller.settings.clear()
                controller.settings.sync()
                self._dispose(controller)

    def test_first_run_setup_dialog_configures_backup_and_pinned_and_imports_json(self) -> None:
        """4-3：首次启动引导、工具菜单默认路径配置与导入 default_paths.json。"""
        import json

        settings = create_app_settings()
        settings.clear()
        settings.sync()

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            ext_backup = str(root / "team_backup").replace("\\", "/")
            pin_a = str(root / "Roles").replace("\\", "/")
            pin_b = str(root / "UI").replace("\\", "/")
            Path(pin_a).mkdir()
            Path(pin_b).mkdir()
            cfg_file = root / "default_paths.json"
            cfg_file.write_text(
                json.dumps({"backup_dir": ext_backup, "pinned_targets": [pin_a, pin_b]}, ensure_ascii=False),
                encoding="utf-8",
            )

            controller = MainController()
            try:
                self.assertTrue(controller.settings.needs_first_run_setup())
                self.assertEqual(controller._pinned_targets, [])

                # 最小尺寸下按钮不得裁切
                preview_dlg = FirstRunSetupDialog(
                    True,
                    controller.source_target_bar.backup_config()[1],
                    controller._pinned_targets,
                    first_run=True,
                    parent=controller.window,
                )
                try:
                    preview_dlg.resize(preview_dlg.minimumSize())
                    preview_dlg.show()
                    self.app.processEvents()
                    clipped: list[str] = []
                    for button in preview_dlg.findChildren(QAbstractButton):
                        if not button.isVisible() or not button.text():
                            continue
                        hint = button.sizeHint()
                        if button.width() + 1 < hint.width() or button.height() + 1 < hint.height():
                            clipped.append(
                                f"{button.text()}({button.width()}×{button.height()} < {hint.width()}×{hint.height()})"
                            )
                    self.assertFalse(clipped, f"默认路径配置弹窗存在按钮裁切: {clipped}")

                    preview_dlg.backup_dir_edit.setText("relative/only")
                    with patch("views.first_run_setup_dialog.QMessageBox.warning") as mock_warn:
                        preview_dlg.save_button.click()
                    self.assertEqual(mock_warn.call_count, 1)
                finally:
                    self._dispose(preview_dlg)

                # 模拟首次启动自动弹窗并导入 default_paths.json 保存
                def _drive_setup_dialog() -> None:
                    active = QApplication.activeModalWidget()
                    self.assertIsInstance(active, FirstRunSetupDialog)
                    assert isinstance(active, FirstRunSetupDialog)
                    with patch(
                        "views.first_run_setup_dialog.QFileDialog.getOpenFileName",
                        return_value=(str(cfg_file), "JSON (*.json)"),
                    ):
                        active.import_config_button.click()
                    active.save_button.click()

                QTimer.singleShot(0, _drive_setup_dialog)
                saved = controller.maybe_show_first_run_setup()
                self.assertTrue(saved)
                self.assertFalse(controller.settings.needs_first_run_setup())
                self.assertEqual(controller.source_target_bar.backup_config(), (True, ext_backup))
                self.assertEqual(controller._pinned_targets, [pin_a, pin_b])
            finally:
                self._wait_threads_released(controller)
                self._dispose(controller)

            # 重启后应直接保留配置且不再视为首次启动
            restarted = MainController()
            try:
                self.assertFalse(restarted.settings.needs_first_run_setup())
                self.assertEqual(restarted.source_target_bar.backup_config(), (True, ext_backup))
                self.assertEqual(restarted._pinned_targets, [pin_a, pin_b])
            finally:
                self._wait_threads_released(restarted)
                restarted.settings.clear()
                restarted.settings.sync()
                self._dispose(restarted)

            # 老用户升级（已有备份目录配置但无 firstRunCompleted 标记）：不应被打扰
            from utils.app_settings import AppSettings

            upgraded_settings = AppSettings(create_app_settings())
            upgraded_settings.clear()
            upgraded_settings.save_backup_config(True, ext_backup)
            upgraded_settings.sync()
            self.assertFalse(upgraded_settings.needs_first_run_setup())
            upgraded_settings.clear()
            upgraded_settings.sync()

    def test_compass_toggle_persists_across_restart(self) -> None:
        settings = create_app_settings()
        settings.clear()
        settings.setValue("preview/compass_visible", False)
        settings.sync()
        window = MainWindow()
        self.assertFalse(window.preview_panel.compass_visible)
        self.assertFalse(window.preview_panel.left_preview.compass.user_visible)

        window.preview_panel.set_compass_visible(True)
        self.assertTrue(window.preview_panel.left_preview.compass.user_visible)
        self._dispose(window)
        settings.clear()
        settings.sync()

    def test_transfer_preview_columns_are_resizable_and_persist(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            target = root / "target"
            action = source / "NW" / "idle"
            action.mkdir(parents=True)
            (action / "idle_001.png").write_bytes(b"frame")
            paths = ["NW/idle/idle_001.png"]
            action_map = {paths[0]: "NW/idle"}

            dialog = TransferPreviewDialog(str(source), str(target), paths, action_map)
            header = dialog.tree.header()
            for column in range(4):
                self.assertEqual(header.sectionResizeMode(column), QHeaderView.Interactive)

            dialog.tree.setColumnWidth(0, 180)
            dialog.tree.setColumnWidth(1, 700)
            dialog.done(1)

            reopened = TransferPreviewDialog(str(source), str(target), paths, action_map)
            self.assertEqual(reopened.tree.columnWidth(0), 180)
            self.assertEqual(reopened.tree.columnWidth(1), 700)
            self._dispose(reopened)
            self._dispose(dialog)

    def test_transfer_preview_can_exclude_one_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            target = root / "target"
            action = source / "player" / "idle"
            action.mkdir(parents=True)
            for name in ["idle_001.png", "idle_002.png"]:
                (action / name).write_bytes(name.encode("ascii"))
            paths = ["player/idle/idle_001.png", "player/idle/idle_002.png"]
            dialog = TransferPreviewDialog(
                str(source),
                str(target),
                paths,
                {path: "player/idle" for path in paths},
            )
            dialog.tree.topLevelItem(0).child(1).setCheckState(0, Qt.Unchecked)

            self.assertEqual(dialog.selected_paths(), ["player/idle/idle_001.png"])
            self._dispose(dialog)

    def test_transfer_preview_confirmation_starts_transfer(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            target = root / "target"
            relative = "player/idle/idle_001.png"
            source_file = source / relative
            target_file = target / relative
            source_file.parent.mkdir(parents=True)
            target_file.parent.mkdir(parents=True)
            source_file.write_bytes(b"new-action-content")
            target_file.write_bytes(b"old-svn-content")
            os.utime(target_file, (1, 1))
            old_mtime = target_file.stat().st_mtime
            file_item = FileDiffItem(
                relative,
                "idle_001.png",
                "different",
                str(source_file),
                str(target_file),
                source_file.stat().st_size,
            )
            action = ActionDiffItem(
                "player/idle",
                "idle",
                "player/idle",
                "different",
                None,
                None,
                [file_item],
            )
            controller = MainController()
            controller.state.left_root_path = str(source)
            controller.state.right_root_path = str(target)
            controller.state.action_items = [action]
            controller.action_diff_panel.populate([action], {relative})
            controller.state.selected_file_paths = {relative}
            backup_dir = root / "backups"
            controller.source_target_bar.set_backup_config(True, str(backup_dir))

            def confirm_dialog() -> None:
                dialog = QApplication.activeModalWidget()
                self.assertIsInstance(dialog, TransferPreviewDialog)
                # 测试目录的来源和目标名字不同，确认窗口会要求先勾选「我已确认」
                dialog.name_mismatch_checkbox.setChecked(True)
                dialog.confirm_button.click()

            QTimer.singleShot(0, confirm_dialog)
            controller.show_transfer_preview()
            self._wait_until(
                lambda: (
                    not controller._transfer_in_progress
                    and not controller._scan_in_progress
                    and target_file.read_bytes() == source_file.read_bytes()
                ),
                timeout=8.0,
            )

            self.assertGreater(target_file.stat().st_mtime, old_mtime)
            self.assertIn("成功 1", controller.transfer_panel.status_label.text())
            self.assertTrue(controller.transfer_panel.details_button.isChecked())
            self.assertIn("开始传输", controller.transfer_panel.log.toPlainText())
            self.assertIn("完成", controller.transfer_panel.log.toPlainText())
            self._wait_threads_released(controller)
            controller.settings.clear()
            controller.settings.sync()
            self._dispose(controller)

    def test_main_window_and_frame_mapping_smoke(self) -> None:
        window = MainWindow()
        self.assertGreaterEqual(window.minimumWidth(), 1100)
        self.assertEqual(window.main_splitter.count(), 2)
        self.assertEqual(SinglePreviewWidget._index_for_progress(0.5, 10), 4)
        self._dispose(window)

    def test_preview_canvases_stay_aligned_with_different_path_lengths(self) -> None:
        window = MainWindow()
        window.preview_panel.set_preview(
            "left",
            PreviewItem(
                side="left",
                relative_path="player/idle",
                source_path="D:/very/long/source/path/with/many/nested/folders/player/idle",
                cache_path=None,
                status="error",
            ),
        )
        window.preview_panel.set_preview(
            "right",
            PreviewItem(
                side="right",
                relative_path="player/idle",
                source_path="D:/SVN/idle",
                cache_path=None,
                status="error",
            ),
        )
        window.resize(1440, 900)
        window.show()
        self.app.processEvents()

        left_canvas = window.preview_panel.left_preview.canvas
        right_canvas = window.preview_panel.right_preview.canvas
        self.assertLessEqual(abs(left_canvas.width() - right_canvas.width()), 1)
        self.assertEqual(left_canvas.height(), right_canvas.height())
        self.assertEqual(
            window.preview_panel.left_preview.layout().contentsMargins(),
            window.preview_panel.right_preview.layout().contentsMargins(),
        )
        self._dispose(window)

    def test_recent_directories_survive_clear_and_restore_on_restart(self) -> None:
        settings = create_app_settings()
        settings.clear()
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "source"
            target = Path(temp_dir) / "target"
            source.mkdir()
            target.mkdir()

            first = MainController()
            first.on_paths_changed(str(source), str(target))
            self._wait_until(lambda: not first._scan_in_progress, timeout=10.0)
            self._wait_threads_released(first)
            self._dispose(first)

            restored = MainController()
            self.assertEqual(
                restored.source_target_bar.paths(),
                (normalize_path(str(source)), normalize_path(str(target))),
            )
            restored.clear_all_lists()
            self.assertEqual(restored.source_target_bar.paths(), ("", ""))
            self._dispose(restored)

            restored_after_clear = MainController()
            self.assertEqual(
                restored_after_clear.source_target_bar.paths(),
                (normalize_path(str(source)), normalize_path(str(target))),
            )
            self._dispose(restored_after_clear)

        settings.clear()
        settings.sync()

    def test_source_change_auto_matches_same_name_target(self) -> None:
        settings = create_app_settings()
        settings.clear()
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            targets = base / "targets"
            (targets / "A_body").mkdir(parents=True)
            (targets / "B_body").mkdir()
            (targets / "group" / "C_body").mkdir(parents=True)
            sources = base / "sources"
            (sources / "B_body").mkdir(parents=True)
            (sources / "C_body").mkdir()
            (sources / "D_body").mkdir()

            controller = MainController()

            def wait_scan_idle() -> None:
                # 业务完成看 _scan_in_progress（硬等待）；线程簿记清空是尽力而为
                self._wait_until(lambda: not controller._scan_in_progress, timeout=10.0)
                self._wait_threads_released(controller)

            # 手动设置一次目标，控制器应记住其父目录作为目标根
            controller.on_paths_changed(str(sources), str(targets / "A_body"))
            wait_scan_idle()
            self.assertEqual(
                normalize_path(str(targets)),
                controller._target_root(),
            )

            # 父目录直查：来源换成 B_body 后目标自动切换为 targets/B_body
            controller.on_paths_changed(str(sources / "B_body"), str(targets / "A_body"))
            wait_scan_idle()
            self.assertEqual(controller.state.right_root_path, normalize_path(str(targets / "B_body")))
            self.assertEqual(controller.source_target_bar.paths()[1], normalize_path(str(targets / "B_body")))

            # 递归兜底：父目录下没有 C_body，但在目标根的子目录里能找到
            controller.on_paths_changed(str(sources / "C_body"), str(targets / "B_body"))
            wait_scan_idle()
            self.assertEqual(
                controller.state.right_root_path,
                normalize_path(str(targets / "group" / "C_body")),
            )

            # 未命中：保留原目标，不触发误匹配
            controller.on_paths_changed(str(sources / "D_body"), str(targets / "group" / "C_body"))
            wait_scan_idle()
            self.assertEqual(controller.state.right_root_path, normalize_path(str(targets / "group" / "C_body")))
            self._dispose(controller)

        settings.clear()
        settings.sync()

    def test_visible_controls_fit_at_minimum_window_size(self) -> None:
        window = MainWindow()
        window.resize(window.minimumSize())
        window.show()
        self.app.processEvents()
        clipped: list[str] = []
        for button in window.findChildren(QAbstractButton):
            if not button.isVisible() or not button.text():
                continue
            hint = button.sizeHint()
            if button.width() + 2 < hint.width() or button.height() + 2 < hint.height():
                clipped.append(f"{button.text()}({button.width()}×{button.height()} < {hint.width()}×{hint.height()})")
        self.assertFalse(clipped, f"按钮文字可能被截断: {clipped}")
        self.assertGreaterEqual(window.main_splitter.sizes()[0], 360)
        self.assertGreaterEqual(window.main_splitter.sizes()[1], 600)
        self.assertLessEqual(window.main_splitter.handleWidth(), 6)
        self.assertGreaterEqual(window.action_container.layout().contentsMargins().right(), 10)
        self.assertGreaterEqual(window.preview_container.layout().contentsMargins().left(), 10)
        self._dispose(window)

    def test_desktop_layout_shows_at_least_eighteen_action_rows(self) -> None:
        window = MainWindow()
        actions = [
            ActionDiffItem(
                action_id=f"action-{index}",
                action_name=f"action_{index:02d}",
                relative_path=f"player/action_{index:02d}",
                status="same",
                source_node=None,
                target_node=None,
                file_diffs=[],
            )
            for index in range(30)
        ]
        window.action_diff_panel.populate(actions)
        window.action_diff_panel.filter_buttons["all"].click()
        window.resize(1440, 900)
        window.show()
        self.app.processEvents()
        view = window.action_diff_panel.view
        viewport_rect = view.viewport().rect()
        visible_rows = sum(
            view.visualRect(window.action_diff_panel.proxy.index(row, 0)).intersects(viewport_rect)
            for row in range(window.action_diff_panel.proxy.rowCount())
        )
        self.assertGreaterEqual(visible_rows, 18)
        self._dispose(window)

    def test_scan_select_transfer_and_rescan_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            target = root / "target"
            source_idle = source / "player" / "idle"
            target_idle = target / "player" / "idle"
            source_idle.mkdir(parents=True)
            target_idle.mkdir(parents=True)

            for index, color in [(1, "red"), (2, "green")]:
                Image.new("RGB", (16, 16), color).save(source_idle / f"idle_{index:03d}.png")
            (target_idle / "idle_001.png").write_bytes((source_idle / "idle_001.png").read_bytes())
            Image.new("RGB", (16, 16), "blue").save(target_idle / "idle_002.png")
            source_mtime = (source_idle / "idle_002.png").stat().st_mtime
            os.utime(target_idle / "idle_002.png", (source_mtime - 10, source_mtime - 10))

            controller = MainController()
            controller.on_paths_changed(str(source), str(target))
            self._wait_until(lambda: not controller._scan_in_progress)

            self.assertEqual([item.action_name for item in controller.state.action_items], ["idle"])
            self.assertFalse(controller.state.selected_file_paths)
            controller.action_diff_panel.view.setCurrentIndex(controller.action_diff_panel.proxy.index(0, 0))
            controller.action_diff_panel.select_changed()
            selected = set(controller.state.selected_file_paths)
            self.assertEqual(selected, {"player/idle/idle_002.png"})
            backup_dir = root / "backups"
            controller.source_target_bar.set_backup_config(True, str(backup_dir))

            controller._start_transfer(sorted(selected))
            self._wait_until(
                lambda: (
                    not controller._transfer_in_progress
                    and not controller._scan_in_progress
                    and not controller.state.selected_file_paths
                    and (target_idle / "idle_002.png").read_bytes()
                    == (source_idle / "idle_002.png").read_bytes()
                ),
                timeout=8.0,
            )

            self.assertEqual(
                (target_idle / "idle_002.png").read_bytes(),
                (source_idle / "idle_002.png").read_bytes(),
            )
            self.assertFalse(controller.state.selected_file_paths)
            self._wait_threads_released(controller)
            controller.clear_all_lists()
            controller.settings.clear()
            controller.settings.sync()
            self._dispose(controller)

    def test_same_directory_scan_previews_animation(self) -> None:
        """左右拖入同一目录：清单照常列出动作，两侧预览都要出动画帧。"""
        settings = create_app_settings()
        settings.clear()
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "hero"
            idle = root / "SE" / "idle"
            idle.mkdir(parents=True)
            for index in (1, 2, 3):
                Image.new("RGB", (16, 16), "red").save(idle / f"idle_{index:03d}.png")

            controller = MainController()
            controller.on_paths_changed(str(root), str(root))
            self._wait_until(lambda: not controller._scan_in_progress, timeout=10.0)

            self.assertEqual([item.action_name for item in controller.state.action_items], ["idle"])
            self.assertIn("同一目录", controller.source_target_bar.status_label.text())
            self.assertEqual(controller.action_diff_panel.proxy.rowCount(), 1)
            self.assertEqual(controller.action_diff_panel.proxy.status_filter, "all")

            preview_panel = controller.preview_panel
            self._wait_until(
                lambda: (
                    preview_panel.left_preview.frame_count == 3
                    and preview_panel.right_preview.frame_count == 3
                ),
                timeout=8.0,
            )
            self.assertEqual(preview_panel.left_preview.action_label.text(), "SE · idle")
            self.assertEqual(preview_panel.frame_slider.maximum() + 1, 3)

            # 再点一次「刷新对比」：依然有清单和动画，不会变成空白
            controller.source_target_bar.refresh_button.click()
            self._wait_until(lambda: not controller._scan_in_progress, timeout=10.0)
            self._wait_until(
                lambda: preview_panel.left_preview.frame_count == 3,
                timeout=8.0,
            )
            self.assertEqual(controller.action_diff_panel.proxy.rowCount(), 1)

            self._wait_threads_released(controller)
            controller.settings.clear()
            controller.settings.sync()
            self._dispose(controller)

    def test_refresh_requested_during_scan_runs_afterwards(self) -> None:
        """扫描进行中再次请求刷新：结束后必须补跑，避免界面停在旧结果。"""
        settings = create_app_settings()
        settings.clear()
        with tempfile.TemporaryDirectory() as temp_dir:
            base = Path(temp_dir)
            first = base / "first"
            second = base / "second"
            for root, action in ((first, "idle"), (second, "attack")):
                target = root / "NW" / action
                target.mkdir(parents=True)
                Image.new("RGB", (8, 8), "red").save(target / f"{action}_001.png")

            controller = MainController()
            controller.on_paths_changed(str(first), str(second))
            # 扫描尚未结束就换成新目录：这次请求被记为 pending
            controller.on_paths_changed(str(second), str(second))
            self.assertTrue(controller._pending_refresh)
            self._wait_until(
                lambda: [item.action_name for item in controller.state.action_items] == ["attack"],
                timeout=10.0,
            )
            self._wait_until(lambda: not controller._scan_in_progress, timeout=10.0)
            self._wait_threads_released(controller)

            self.assertEqual([item.action_name for item in controller.state.action_items], ["attack"])
            self.assertIn("同一目录", controller.source_target_bar.status_label.text())
            controller.settings.clear()
            controller.settings.sync()
            self._dispose(controller)

    @classmethod
    def _wait_until(cls, predicate, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            cls.app.processEvents()
            if predicate():
                return
            time.sleep(0.01)
        raise AssertionError("等待 Qt 异步任务超时")

    @classmethod
    def _wait_threads_released(cls, controller, timeout: float = 2.0) -> None:
        """尽力等待线程簿记清空，超时静默返回。

        高负载下 Qt 的线程收尾事件（thread.finished 投递）可能延迟数秒才送达，
        但线程本身早已执行完毕，仅 _active_threads/_threads 列表未清空；这属于
        簿记抖动，不应导致测试失败。真正的业务完成由各测试对 _scan_in_progress
        等逻辑标志的硬等待保证。
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            cls.app.processEvents()
            if not getattr(controller, "_active_threads", None) and not getattr(controller, "_threads", None):
                return
            time.sleep(0.01)

    @classmethod
    def _dispose(cls, widget) -> None:
        # 先等后台线程真正结束（而非列表清空）；若簿记未及时送达导致 closeEvent
        # 弹出“任务进行中”确认框，用定时器自动点击“是”，避免模态卡死
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            cls.app.processEvents()
            threads = list(getattr(widget, "_active_threads", []) or []) + list(
                getattr(widget, "_threads", []) or []
            )
            if all(_thread_settled(thread) for thread in threads):
                break
            time.sleep(0.01)
        if getattr(widget, "_active_threads", None) or getattr(widget, "_threads", None):
            QTimer.singleShot(0, lambda: cls._dismiss_modal_question(widget))
        widget.close()
        widget.deleteLater()
        cls.app.sendPostedEvents(None, QEvent.DeferredDelete)
        cls.app.processEvents()

    @staticmethod
    def _dismiss_modal_question(widget) -> None:
        modal = QApplication.activeModalWidget()
        if isinstance(modal, QMessageBox) and modal.parent() in (widget, getattr(widget, "window", None)):
            yes = modal.button(QMessageBox.StandardButton.Yes)
            if yes is not None:
                yes.click()


@unittest.skipUnless(HAS_QT, "需要安装 PySide6")
class RedundancyDialogTests(unittest.TestCase):
    def setUp(self) -> None:
        # 清掉上一个用例残留的规则持久化，保证默认值断言稳定
        create_app_settings().clear()

    @classmethod
    def setUpClass(cls) -> None:
        cls.settings_dir = tempfile.TemporaryDirectory()
        cls._prev_format = QSettings.defaultFormat()
        QSettings.setDefaultFormat(QSettings.IniFormat)
        QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, cls.settings_dir.name)
        cls.app = QApplication.instance() or QApplication([])

    @classmethod
    def tearDownClass(cls) -> None:
        QSettings.setDefaultFormat(cls._prev_format)
        cls.settings_dir.cleanup()

    @staticmethod
    def _make_tree(root: Path) -> None:
        """角色输出图结构：角色/方向/动作/帧。"""
        for relative in [
            "501_body/E/idle/idle_001.png",  # 保留动作
            "501_body/E/run/run_001.png",  # 保留动作
            "501_body/E/attack/attack_001.png",  # 冗余：E 方向非保留动作
            "501_body/W/attack/attack_001.png",  # 基准方向，永不冗余
            "502_body/S/hurt/hurt_001.png",  # 冗余：S 方向非保留动作
        ]:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"png")

    def test_default_rules_scan_and_move_to_backup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            scan_root = root / "角色输出图"
            backup = root / "backup"
            self._make_tree(scan_root)
            dialog = RedundancyDialog(default_root=str(scan_root))
            dialog.show()
            self.assertEqual(dialog.directions_edit.text(), "E, N, S")
            self.assertEqual(dialog.keep_edit.text(), "idle, run")

            dialog.start_scan()
            self._wait_until(
                lambda: not dialog._scanning and dialog.tree.topLevelItemCount() == 2, timeout=8.0
            )
            rows = {
                dialog.tree.topLevelItem(index).text(5)
                for index in range(dialog.tree.topLevelItemCount())
            }
            self.assertEqual(rows, {"501_body/E/attack", "502_body/S/hurt"})
            self.assertIn("已选 2/2", dialog.info_label.text())

            dialog.backup_edit.setText(str(backup))
            self.assertTrue(dialog.move_button.isEnabled())

            def confirm_move() -> None:
                box = QApplication.activeModalWidget()
                self.assertIsInstance(box, QMessageBox)
                box.button(QMessageBox.StandardButton.Yes).click()

            QTimer.singleShot(0, confirm_move)
            dialog.start_move()
            self._wait_until(lambda: not dialog._moving, timeout=10.0)
            self._wait_threads_released(dialog)

            self.assertTrue((backup / "501_body" / "E" / "attack" / "attack_001.png").is_file())
            self.assertTrue((backup / "502_body" / "S" / "hurt" / "hurt_001.png").is_file())
            self.assertFalse((scan_root / "501_body" / "E" / "attack").exists())
            self.assertTrue((scan_root / "501_body" / "W" / "attack" / "attack_001.png").is_file())
            self.assertTrue((scan_root / "501_body" / "E" / "idle" / "idle_001.png").is_file())
            self.assertEqual(dialog.tree.topLevelItemCount(), 0)
            self.assertTrue(dialog.moved_anything)
            self.assertEqual(dialog.scanned_root(), str(scan_root))
            dialog.settings.clear()
            dialog.settings.sync()
            self._dispose(dialog)

    def test_rule_fields_are_editable(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            scan_root = root / "角色输出图"
            self._make_tree(scan_root)
            dialog = RedundancyDialog(default_root=str(scan_root))
            dialog.directions_edit.setText("NE, S")
            dialog.keep_edit.setText("idle")

            dialog.start_scan()
            self._wait_until(
                lambda: not dialog._scanning and dialog.tree.topLevelItemCount() == 1, timeout=8.0
            )
            self.assertEqual(dialog.tree.topLevelItem(0).text(5), "502_body/S/hurt")
            dialog.settings.clear()
            dialog.settings.sync()
            self._dispose(dialog)

    def test_move_blocked_when_backup_inside_scan_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            scan_root = root / "角色输出图"
            self._make_tree(scan_root)
            dialog = RedundancyDialog(default_root=str(scan_root))
            dialog.start_scan()
            self._wait_until(
                lambda: not dialog._scanning and dialog.tree.topLevelItemCount() == 2, timeout=8.0
            )
            dialog.backup_edit.setText(str(scan_root / "backup"))

            def dismiss_warning() -> None:
                box = QApplication.activeModalWidget()
                if isinstance(box, QMessageBox):
                    box.button(QMessageBox.StandardButton.Ok).click()

            QTimer.singleShot(0, dismiss_warning)
            dialog.start_move()
            self.app.processEvents()

            self.assertFalse(dialog._moving)
            self.assertTrue((scan_root / "501_body" / "E" / "attack" / "attack_001.png").is_file())
            dialog.settings.clear()
            dialog.settings.sync()
            self._dispose(dialog)

    @classmethod
    def _wait_until(cls, predicate, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            cls.app.processEvents()
            if predicate():
                return
            time.sleep(0.01)
        raise AssertionError("等待 Qt 异步任务超时")

    @classmethod
    def _wait_threads_released(cls, controller, timeout: float = 2.0) -> None:
        """尽力等待线程簿记清空，超时静默返回。

        高负载下 Qt 的线程收尾事件（thread.finished 投递）可能延迟数秒才送达，
        但线程本身早已执行完毕，仅 _active_threads/_threads 列表未清空；这属于
        簿记抖动，不应导致测试失败。真正的业务完成由各测试对 _scan_in_progress
        等逻辑标志的硬等待保证。
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            cls.app.processEvents()
            if not getattr(controller, "_active_threads", None) and not getattr(controller, "_threads", None):
                return
            time.sleep(0.01)

    @classmethod
    def _dispose(cls, widget) -> None:
        # 先等后台线程真正结束（而非列表清空）；若簿记未及时送达导致 closeEvent
        # 弹出“任务进行中”确认框，用定时器自动点击“是”，避免模态卡死
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            cls.app.processEvents()
            threads = list(getattr(widget, "_active_threads", []) or []) + list(
                getattr(widget, "_threads", []) or []
            )
            if all(_thread_settled(thread) for thread in threads):
                break
            time.sleep(0.01)
        if getattr(widget, "_active_threads", None) or getattr(widget, "_threads", None):
            QTimer.singleShot(0, lambda: cls._dismiss_modal_question(widget))
        widget.close()
        widget.deleteLater()
        cls.app.sendPostedEvents(None, QEvent.DeferredDelete)
        cls.app.processEvents()

    @staticmethod
    def _dismiss_modal_question(widget) -> None:
        modal = QApplication.activeModalWidget()
        if isinstance(modal, QMessageBox) and modal.parent() in (widget, getattr(widget, "window", None)):
            yes = modal.button(QMessageBox.StandardButton.Yes)
            if yes is not None:
                yes.click()


@unittest.skipUnless(HAS_QT, "需要安装 PySide6")
class ExtraFilesAlertUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.settings_dir = tempfile.TemporaryDirectory()
        cls._prev_format = QSettings.defaultFormat()
        QSettings.setDefaultFormat(QSettings.IniFormat)
        QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, cls.settings_dir.name)
        cls.app = QApplication.instance() or QApplication([])

    @classmethod
    def tearDownClass(cls) -> None:
        QSettings.setDefaultFormat(cls._prev_format)
        cls.settings_dir.cleanup()

    def setUp(self) -> None:
        settings = create_app_settings()
        settings.clear()
        settings.sync()

    def tearDown(self) -> None:
        settings = create_app_settings()
        settings.clear()
        settings.sync()

    @staticmethod
    def _make_file(rel: str, status: str) -> FileDiffItem:
        return FileDiffItem(
            rel,
            Path(rel).name,
            status,
            f"src/{rel}" if status != "only_right" else None,
            f"dst/{rel}" if status != "only_left" else None,
            100,
        )

    def test_action_diff_panel_highlights_only_existing_target_extras(self) -> None:
        actions = [
            ActionDiffItem(
                "e/ride_idle",
                "ride_idle",
                "E/ride_idle",
                "different",
                None,
                None,
                [self._make_file(f"E/ride_idle/v2_{i}.png", "only_left") for i in range(8)]
                + [self._make_file(f"E/ride_idle/old_{i}.png", "only_right") for i in range(8)],
            ),
            ActionDiffItem(
                "se/idle",
                "idle",
                "SE/idle",
                "different",
                None,
                None,
                [self._make_file(f"SE/idle/idle_{i}.png", "different") for i in range(6)]
                + [self._make_file(f"SE/idle/idle_{i}.png", "only_left") for i in range(6, 8)],
            ),
            ActionDiffItem(
                "se/attack",
                "attack",
                "SE/attack",
                "different",
                None,
                None,
                [self._make_file(f"SE/attack/a_{i}.png", "different") for i in range(8)],
            ),
            ActionDiffItem(
                "w/hurt",
                "hurt",
                "W/hurt",
                "different",
                None,
                None,
                [self._make_file(f"W/hurt/h_{i}.png", "different") for i in range(7)]
                + [self._make_file("W/hurt/h_7.png", "only_right")],
            ),
            ActionDiffItem(
                "ne/skill",
                "skill",
                "NE/skill",
                "only_left",
                None,
                None,
                [self._make_file(f"NE/skill/s_{i}.png", "only_left") for i in range(8)],
            ),
            ActionDiffItem(
                "s/walk",
                "walk",
                "S/walk",
                "same",
                None,
                None,
                [self._make_file("S/walk/w_0.png", "same")],
            ),
        ]

        panel = ActionDiffPanel()
        panel.populate(actions)
        panel.filter_buttons["all"].click()

        by_path = {
            panel.model.item(row, 0).data(Qt.UserRole + 2).relative_path: row
            for row in range(panel.model.rowCount())
        }

        for path, expected_text in [("E/ride_idle", "+8 -8"), ("SE/idle", "+2 ~6")]:
            row = by_path[path]
            change_item = panel.model.item(row, 5)
            self.assertEqual(change_item.text(), expected_text)
            self.assertEqual(change_item.foreground().color().name(), "#ff6b5e")
            self.assertTrue(change_item.font().bold())
            self.assertIn("比 SVN 多出", change_item.toolTip())

        for path in ("SE/attack", "W/hurt", "NE/skill"):
            row = by_path[path]
            change_item = panel.model.item(row, 5)
            self.assertIsNone(change_item.data(Qt.ForegroundRole))
            self.assertFalse(change_item.font().bold())
            # 普通行没有红色强提示（现在会有 +N/~N 的大白话说明，但不能出现「多出」警告）
            self.assertNotIn("多出", change_item.toolTip())

        # 新增待传仍保持绿色，不变红
        skill_row = by_path["NE/skill"]
        self.assertEqual(panel.model.item(skill_row, 4).foreground().color().name(), "#4caf50")

        # 已一致保持绿色且不加粗
        walk_row = by_path["S/walk"]
        self.assertEqual(panel.model.item(walk_row, 5).foreground().color().name(), "#4caf50")
        self.assertFalse(panel.model.item(walk_row, 5).font().bold())

        # 展开 E/ride_idle：only_left 子行「变化」列标红 +1，only_right 不标
        ride_proxy = panel.proxy.mapFromSource(panel.model.index(by_path["E/ride_idle"], 0))
        panel._on_expanded(ride_proxy)
        ride_parent = panel.model.item(by_path["E/ride_idle"], 0)
        self.assertEqual(ride_parent.rowCount(), 16)
        for idx in range(8):
            child_change = ride_parent.child(idx, 5)
            self.assertEqual(child_change.text(), "+1")
            self.assertEqual(child_change.foreground().color().name(), "#ff6b5e")
            self.assertTrue(child_change.font().bold())
            self.assertIn("多出", child_change.toolTip())
        for idx in range(8, 16):
            child_change = ride_parent.child(idx, 5)
            self.assertEqual(child_change.text(), "")
            self.assertIsNone(child_change.data(Qt.ForegroundRole))
            self.assertFalse(child_change.font().bold())

        # 展开新增待传 NE/skill：子行不标红 +1
        skill_proxy = panel.proxy.mapFromSource(panel.model.index(skill_row, 0))
        panel._on_expanded(skill_proxy)
        skill_parent = panel.model.item(skill_row, 0)
        for idx in range(8):
            child_change = skill_parent.child(idx, 5)
            self.assertEqual(child_change.text(), "")
            self.assertIsNone(child_change.data(Qt.ForegroundRole))
        self._dispose(panel)

    def test_transfer_preview_dialog_flags_extra_files_and_clears_on_uncheck(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            target = root / "target"

            # E/ride_idle: +2 -2（0 覆盖）
            for rel in ("E/ride_idle/v2_001.png", "E/ride_idle/v2_002.png"):
                (source / rel).parent.mkdir(parents=True, exist_ok=True)
                (source / rel).write_bytes(b"new")
            for rel in ("E/ride_idle/old_001.png", "E/ride_idle/old_002.png"):
                (target / rel).parent.mkdir(parents=True, exist_ok=True)
                (target / rel).write_bytes(b"old")

            # SE/attack: ~1（仅覆盖，无多出）
            (source / "SE/attack").mkdir(parents=True, exist_ok=True)
            (target / "SE/attack").mkdir(parents=True, exist_ok=True)
            (source / "SE/attack/a_001.png").write_bytes(b"new-a")
            (target / "SE/attack/a_001.png").write_bytes(b"old-a")

            # NE/skill: +1（全新动作，目标无该动作）
            (source / "NE/skill").mkdir(parents=True, exist_ok=True)
            (source / "NE/skill/s_001.png").write_bytes(b"new-s")

            rel_paths = [
                "E/ride_idle/v2_001.png",
                "E/ride_idle/v2_002.png",
                "SE/attack/a_001.png",
                "NE/skill/s_001.png",
            ]
            action_map = {
                "E/ride_idle/v2_001.png": "E/ride_idle",
                "E/ride_idle/v2_002.png": "E/ride_idle",
                "SE/attack/a_001.png": "SE/attack",
                "NE/skill/s_001.png": "NE/skill",
            }
            statuses = {
                "E/ride_idle": "different",
                "SE/attack": "different",
                "NE/skill": "only_left",
            }

            dialog = TransferPreviewDialog(
                str(source),
                str(target),
                rel_paths,
                action_map,
                backup_enabled=True,
                backup_dir="D:/Temp/Bak",
                action_statuses=statuses,
            )
            dialog.show()
            self.app.processEvents()

            expected_red = dialog._extra_fg.name()
            self.assertTrue(dialog.extra_warning_label.isVisibleTo(dialog))
            self.assertIn("1 个已存在动作包含 2 个", dialog.extra_warning_label.text())
            self.assertIn("比 SVN 多出", dialog.extra_warning_label.text())

            groups = {
                dialog.tree.topLevelItem(i).text(0): dialog.tree.topLevelItem(i)
                for i in range(dialog.tree.topLevelItemCount())
            }
            ride_group = groups["ride_idle"]
            self.assertEqual(ride_group.text(2), "2 个 · 多2")
            self.assertEqual(ride_group.foreground(2).color().name(), expected_red)
            self.assertTrue(ride_group.font(2).bold())
            for i in range(2):
                child = ride_group.child(i)
                self.assertEqual(child.text(2), "新增 · 多出")
                self.assertEqual(child.foreground(2).color().name(), expected_red)
                self.assertTrue(child.font(2).bold())

            attack_group = groups["attack"]
            self.assertEqual(attack_group.text(2), "1 个文件")
            self.assertIsNone(attack_group.data(2, Qt.ForegroundRole))
            self.assertEqual(attack_group.child(0).text(2), "覆盖")
            self.assertIsNone(attack_group.child(0).data(2, Qt.ForegroundRole))

            skill_group = groups["skill"]
            self.assertEqual(skill_group.text(2), "1 个文件")
            self.assertIsNone(skill_group.data(2, Qt.ForegroundRole))
            self.assertEqual(skill_group.child(0).text(2), "新增")
            self.assertIsNone(skill_group.child(0).data(2, Qt.ForegroundRole))

            # 取消勾选其中 1 个多出文件 -> 多1 同步更新
            ride_group.child(0).setCheckState(0, Qt.Unchecked)
            self.assertEqual(ride_group.text(2), "2 个 · 多1")
            self.assertIn("1 个已存在动作包含 1 个", dialog.extra_warning_label.text())

            # 全部取消该动作的多出文件 -> 恢复正常样式并隐藏警告条
            ride_group.child(1).setCheckState(0, Qt.Unchecked)
            self.assertEqual(ride_group.text(2), "2 个文件")
            self.assertIsNone(ride_group.data(2, Qt.ForegroundRole))
            self.assertIsNone(ride_group.data(2, Qt.FontRole))
            self.assertEqual(ride_group.toolTip(2), "")
            self.assertFalse(dialog.extra_warning_label.isVisibleTo(dialog))

            # 重新勾选 -> 红色提醒立即恢复
            ride_group.child(0).setCheckState(0, Qt.Checked)
            self.assertEqual(ride_group.text(2), "2 个 · 多1")
            self.assertEqual(ride_group.foreground(2).color().name(), expected_red)
            self.assertTrue(dialog.extra_warning_label.isVisibleTo(dialog))

            # 浅色独立窗口使用高对比度深红 #d32f2f
            self.assertEqual(expected_red, "#d32f2f")

            # 全不选 / 全选 按钮同样同步清理和恢复红色提示
            dialog.clear_button.click()
            self.assertEqual(ride_group.text(2), "2 个文件")
            self.assertIsNone(ride_group.data(2, Qt.ForegroundRole))
            self.assertIsNone(ride_group.data(2, Qt.FontRole))
            self.assertFalse(dialog.extra_warning_label.isVisibleTo(dialog))
            dialog.select_all_button.click()
            self.assertEqual(ride_group.text(2), "2 个 · 多2")
            self.assertEqual(ride_group.foreground(2).color().name(), expected_red)
            self.assertTrue(dialog.extra_warning_label.isVisibleTo(dialog))
            self._dispose(dialog)

            # 大小写不敏感匹配：action_statuses 小写键应匹配目录大写键
            ci_dialog = TransferPreviewDialog(
                str(source),
                str(target),
                ["E/ride_idle/v2_001.png"],
                {"e/ride_idle/v2_001.png": "E/ride_idle"},
                action_statuses={"e/ride_idle": "different"},
            )
            ci_dialog.show()
            self.app.processEvents()
            self.assertTrue(ci_dialog.extra_warning_label.isVisibleTo(ci_dialog))
            self.assertEqual(ci_dialog.tree.topLevelItem(0).child(0).text(2), "新增 · 多出")
            self._dispose(ci_dialog)

            # 图集条目：成对覆盖保持「覆盖」不标红；目标已有 .png 缺 .plist 时仅缺口 .plist 标红
            (source / "boss_se_attack.png").write_bytes(b"new-atlas-png")
            (source / "boss_se_attack.plist").write_text("<plist>new</plist>", encoding="utf-8")
            (target / "boss_se_attack.png").write_bytes(b"old-atlas-png")
            (target / "boss_se_attack.plist").write_text("<plist>old</plist>", encoding="utf-8")
            atlas_paired_dialog = TransferPreviewDialog(
                str(source),
                str(target),
                ["boss_se_attack.png", "boss_se_attack.plist"],
                {
                    "boss_se_attack.png": "boss_se_attack.png",
                    "boss_se_attack.plist": "boss_se_attack.png",
                },
                action_statuses={"boss_se_attack.png": "different"},
            )
            atlas_paired_dialog.show()
            self.app.processEvents()
            self.assertFalse(atlas_paired_dialog.extra_warning_label.isVisibleTo(atlas_paired_dialog))
            atlas_group = atlas_paired_dialog.tree.topLevelItem(0)
            self.assertEqual(atlas_group.text(2), "2 个文件")
            self.assertIsNone(atlas_group.data(2, Qt.ForegroundRole))
            for idx in range(2):
                self.assertEqual(atlas_group.child(idx).text(2), "覆盖")
                self.assertIsNone(atlas_group.child(idx).data(2, Qt.ForegroundRole))
            self._dispose(atlas_paired_dialog)

            (target / "boss_se_attack.plist").unlink()
            atlas_missing_plist_dialog = TransferPreviewDialog(
                str(source),
                str(target),
                ["boss_se_attack.png"],
                {"boss_se_attack.png": "boss_se_attack.png"},
                action_statuses={"boss_se_attack.png": "different"},
            )
            atlas_missing_plist_dialog.show()
            self.app.processEvents()
            self.assertTrue(atlas_missing_plist_dialog.extra_warning_label.isVisibleTo(atlas_missing_plist_dialog))
            atlas_partial = atlas_missing_plist_dialog.tree.topLevelItem(0)
            self.assertEqual(atlas_partial.text(2), "2 个 · 多1")
            by_name = {atlas_partial.child(i).text(0): atlas_partial.child(i) for i in range(2)}
            self.assertEqual(by_name["boss_se_attack.png"].text(2), "覆盖")
            self.assertEqual(by_name["boss_se_attack.plist"].text(2), "新增 · 多出")
            self.assertEqual(
                by_name["boss_se_attack.plist"].foreground(2).color().name(),
                atlas_missing_plist_dialog._extra_fg.name(),
            )
            self._dispose(atlas_missing_plist_dialog)

            # 不传 action_statuses 时，仅靠目标目录已有文件也能检出 +2 -2 多出情况
            fallback_dialog = TransferPreviewDialog(
                str(source),
                str(target),
                ["E/ride_idle/v2_001.png"],
                {"E/ride_idle/v2_001.png": "E/ride_idle"},
            )
            fallback_dialog.show()
            self.app.processEvents()
            self.assertTrue(fallback_dialog.extra_warning_label.isVisibleTo(fallback_dialog))
            self.assertEqual(fallback_dialog.tree.topLevelItem(0).child(0).text(2), "新增 · 多出")
            self._dispose(fallback_dialog)

            # 纯新增待传动作（无 action_statuses 且目标无目录）保持普通“新增”，不标红
            new_only_dialog = TransferPreviewDialog(
                str(source),
                str(target),
                ["NE/skill/s_001.png"],
                {"NE/skill/s_001.png": "NE/skill"},
            )
            new_only_dialog.show()
            self.app.processEvents()
            self.assertFalse(new_only_dialog.extra_warning_label.isVisibleTo(new_only_dialog))
            self.assertEqual(new_only_dialog.tree.topLevelItem(0).child(0).text(2), "新增")
            self._dispose(new_only_dialog)

    def test_main_controller_show_transfer_preview_passes_statuses_and_dark_theme(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            source = root / "source"
            target = root / "target"
            (source / "E/ride_idle").mkdir(parents=True)
            (target / "E/ride_idle").mkdir(parents=True)
            (source / "E/ride_idle/v2_001.png").write_bytes(b"new")
            (target / "E/ride_idle/old_001.png").write_bytes(b"old")

            diffs = [
                FileDiffItem("E/ride_idle/v2_001.png", "v2_001.png", "only_left", str(source / "E/ride_idle/v2_001.png"), None, 3),
                FileDiffItem("E/ride_idle/old_001.png", "old_001.png", "only_right", None, str(target / "E/ride_idle/old_001.png"), 3),
            ]
            action = ActionDiffItem("E/ride_idle", "ride_idle", "E/ride_idle", "different", None, None, diffs)

            controller = MainController()
            controller.state.left_root_path = str(source)
            controller.state.right_root_path = str(target)
            controller.state.action_items = [action]
            controller.action_diff_panel.populate([action], {"E/ride_idle/v2_001.png"})
            controller.state.selected_file_paths = {"E/ride_idle/v2_001.png"}

            observed: dict[str, object] = {}

            def inspect_and_reject() -> None:
                modal = QApplication.activeModalWidget()
                observed["is_dialog"] = isinstance(modal, TransferPreviewDialog)
                if isinstance(modal, TransferPreviewDialog):
                    observed["parent_is_window"] = modal.parent() is controller.window
                    observed["fg"] = modal._extra_fg.name()
                    observed["visible"] = modal.extra_warning_label.isVisibleTo(modal)
                    observed["status"] = modal.tree.topLevelItem(0).child(0).text(2)
                    modal.reject()

            QTimer.singleShot(0, inspect_and_reject)
            controller.show_transfer_preview()

            self.assertEqual(
                observed,
                {
                    "is_dialog": True,
                    "parent_is_window": True,
                    "fg": "#ff6b5e",
                    "visible": True,
                    "status": "新增 · 多出",
                },
            )
            self._dispose(controller)

    @classmethod
    def _dispose(cls, widget) -> None:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            cls.app.processEvents()
            threads = list(getattr(widget, "_active_threads", []) or []) + list(
                getattr(widget, "_threads", []) or []
            )
            if all(_thread_settled(thread) for thread in threads):
                break
            time.sleep(0.01)
        if getattr(widget, "_active_threads", None) or getattr(widget, "_threads", None):
            QTimer.singleShot(0, lambda: UiWorkflowTests._dismiss_modal_question(widget))
        widget.close()
        widget.deleteLater()
        cls.app.sendPostedEvents(None, QEvent.DeferredDelete)
        cls.app.processEvents()


if __name__ == "__main__":
    unittest.main()
