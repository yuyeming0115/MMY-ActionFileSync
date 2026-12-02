"""常用目录与最近目录管理：从 main_controller.py 拆出来的一块，负责路径切换与预设列表。

它负责 3 件事：
1. 来源或目标路径改变时更新状态、保存最近目录、触发防错检查与扫描（on_paths_changed、_on_preview_path_dropped）；
2. 管理右侧常用目录的钉固、取消固定、排序与一键切换（switch_to_pinned_target 等）；
3. 启动时恢复上次目录、最近列表、常用目录，并串联备份设置与同步模式恢复（restore_initial_state）。

本模块不接收后台线程信号（全部由主线程的用户操作或启动流程调用），
因此按约定作为普通 Python 类实现，不需要继承 QObject。
注意 host.state 会在清空界面时整体替换，因此这里每次都现取 self._host.state，不提前缓存 state。
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QFileDialog, QMessageBox

from models.sync_options import SYNC_MODE_UI
from utils.path_matcher import normalize_path
from utils.pinned_paths import (
    add_pinned_path,
    contains_pinned_path,
    move_pinned_path,
    remove_pinned_path,
)

if TYPE_CHECKING:
    from controllers.main_controller import MainController


class PathPresets:
    """负责路径切换、最近目录菜单与右侧常用目录预设。"""

    def __init__(self, host: "MainController") -> None:
        self._host = host

    def on_paths_changed(self, source_path: str, target_path: str) -> None:
        """响应来源/目标目录变化，自动匹配、持久化并触发扫描对比。"""
        host = self._host
        # 入口统一归一化，保证拖放/对话框/设置恢复等来源的路径可正确比较
        source_path = normalize_path(source_path)
        target_path = normalize_path(target_path)
        source_changed = source_path != host.state.left_root_path
        target_changed = target_path != host.state.right_root_path
        final_target = target_path

        if source_changed or target_changed:
            host.state.ui_target_overrides.clear()

        # 来源变化（拖入/选择）时，自动在目标侧寻找同名文件夹并填入（仅动作/图集模式）
        if (
            source_changed
            and not target_changed
            and source_path
            and host.state.sync_options.mode != SYNC_MODE_UI
        ):
            final_target = host.target_guard.auto_match(source_path, target_path)

        # 用户手动更换目标时，记住其父目录作为目标根，供后续自动匹配递归兜底
        if target_changed:
            host.target_guard.remember_target_root(final_target)

        host.state.left_root_path = source_path
        host.state.right_root_path = final_target
        host.settings.save_last_paths(source_path, final_target)
        if host.source_target_bar.paths() != (source_path, final_target):
            host.source_target_bar.set_paths(source_path, final_target)
        # 每次路径变化后都检查一次：来源和目标不同名就在目标框右上角报警
        host.target_guard.update_warning()
        host.source_target_bar.refresh_button.setEnabled(bool(source_path and final_target))
        self._append_recent("source", source_path)
        self._append_recent("target", final_target)
        self._refresh_recent_menus()
        if source_path and final_target:
            host.refresh_compare()

    def _on_preview_path_dropped(self, role: str, path: str) -> None:
        """预览画布拖入目录：按 role 更新对应来源/目标目录并触发对比。"""
        host = self._host
        source = path if role == "source" else (host.state.left_root_path or "")
        target = path if role == "target" else (host.state.right_root_path or "")
        host.source_target_bar.set_paths(source, target)
        self.on_paths_changed(source, target)

    def _append_recent(self, role: str, path: str) -> None:
        """把目录追加到对应角色的最近列表（去重、最多保留 10 条、最新在前）。"""
        self._host.settings.add_recent_path(role, path)

    def _refresh_recent_menus(self) -> None:
        """从持久化读取最近目录列表并刷新来源/目标下拉菜单。"""
        host = self._host
        host.source_target_bar.set_recent_paths(
            host.settings.recent_paths("source"),
            host.settings.recent_paths("target"),
        )

    def switch_to_pinned_target(self, path: str) -> None:
        """一键切换右侧目标目录到已固定的常用目录。"""
        host = self._host
        if host._scan_in_progress or host._transfer_in_progress:
            return
        normalized = normalize_path(path.strip())
        if not normalized:
            return
        if not Path(normalized).is_dir():
            host.transfer_panel.append_log(f"右侧常用目录不存在: {normalized}", "warning")
            reply = QMessageBox.question(
                host.window,
                "常用目录不存在",
                f"右侧常用目录不存在或暂不可访问：\n{normalized}\n\n是否将其从右侧常用目录中取消固定？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply == QMessageBox.Yes:
                self.unpin_target_path(normalized)
            else:
                host.source_target_bar.sync_pinned_state()
            return
        current_source = host.state.left_root_path or ""
        current_target = host.state.right_root_path or ""
        # 常用目录通常是「装着很多角色的总目录」：里面有和来源同名的文件夹就直接进去
        normalized = host.target_guard.descend_to_same_name(current_source, normalized)
        if current_target and normalize_path(current_target).casefold() == normalized.casefold():
            host.source_target_bar.sync_pinned_state()
            if current_source and host.state.compare_result is None:
                host.refresh_compare()
            return
        host.source_target_bar.set_paths(current_source, normalized)
        host.transfer_panel.append_log(f"已切换右侧目标目录: {normalized}", "info")
        self.on_paths_changed(current_source, normalized)
        if not current_source:
            host.source_target_bar.set_scan_status("已切换右侧目录，请选择来源目录", "idle")

    def toggle_pin_current_target(self) -> None:
        """钉住或取消固定当前右侧目录。"""
        host = self._host
        current = normalize_path(host.source_target_bar.target_field.path().strip())
        if not current:
            return
        if contains_pinned_path(host._pinned_targets, current):
            self.unpin_target_path(current)
        else:
            self.pin_target_path(current)

    def add_pinned_target(self) -> None:
        """通过目录选择器添加并固定右侧常用目录。"""
        host = self._host
        path = QFileDialog.getExistingDirectory(
            host.window,
            "选择要固定的右侧常用目录",
            host.state.right_root_path or "",
        )
        if path:
            self.pin_target_path(path)

    def pin_target_path(self, path: str) -> None:
        """固定指定路径到右侧常用目录。"""
        host = self._host
        normalized = normalize_path(path.strip())
        if not normalized:
            return
        updated, changed = add_pinned_path(host._pinned_targets, normalized)
        if not changed:
            host.source_target_bar.sync_pinned_state()
            host.transfer_panel.append_log(f"该目录已在右侧常用目录中: {normalized}", "info")
            return
        host._pinned_targets = updated
        self._save_pinned_targets()
        host.source_target_bar.set_pinned_targets(host._pinned_targets)
        host.transfer_panel.append_log(f"已固定右侧常用目录: {normalized}", "info")

    def unpin_target_path(self, path: str) -> None:
        """取消固定指定右侧常用目录。"""
        host = self._host
        normalized = normalize_path(path.strip())
        updated, changed = remove_pinned_path(host._pinned_targets, normalized)
        if not changed:
            return
        host._pinned_targets = updated
        self._save_pinned_targets()
        host.source_target_bar.set_pinned_targets(host._pinned_targets)
        host.transfer_panel.append_log(f"已取消固定右侧常用目录: {normalized}", "info")

    def move_pinned_target(self, path: str, delta: int) -> None:
        """左右调整右侧常用目录的排序位置。"""
        host = self._host
        updated, changed = move_pinned_path(host._pinned_targets, path, delta)
        if not changed:
            return
        host._pinned_targets = updated
        self._save_pinned_targets()
        host.source_target_bar.set_pinned_targets(host._pinned_targets)

    def _save_pinned_targets(self) -> None:
        self._host.settings.save_pinned_targets(self._host._pinned_targets)

    def restore_initial_state(self) -> None:
        """启动时恢复上次目录、最近菜单、常用目录、备份设置和同步模式。"""
        host = self._host
        source, target = host.settings.last_paths()
        host.state.left_root_path = source
        host.state.right_root_path = target
        host.source_target_bar.set_paths(source, target)
        host.source_target_bar.refresh_button.setEnabled(bool(source and target))
        self._refresh_recent_menus()
        host._pinned_targets = host.settings.pinned_targets()
        host.source_target_bar.set_pinned_targets(host._pinned_targets)
        host.backup_settings.restore()
        host._restore_sync_options()
        # 启动时恢复了上次的目录，也要检查一次是否同名
        host.target_guard.update_warning()
        if source and target:
            host.source_target_bar.set_scan_status("已恢复上次目录，点击“刷新对比”开始扫描", "idle")
