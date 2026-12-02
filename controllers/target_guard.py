"""目标目录防错：从 main_controller.py 拆出来的一块，只管「目标目录有没有选对」。

它负责 4 件事：
1. 换来源时，自动在目标那边找同名文件夹（auto_match）；
2. 来源和目标文件夹名不一样时，在目标框右上角显示红字警告和修正链接（update_warning）；
3. 点修正链接时，新建或切换到同名文件夹（apply_suggestion）；
4. 点「右侧常用」里的总目录时，自动进入和来源同名的子文件夹（descend_to_same_name）。

为什么要拆出来：main_controller.py 有 1000 多行，什么都管，改一处容易影响别处。
拆成一个个小文件后，每个文件只管一件事，读代码、改代码都更容易。

关于 self._host：
这个类需要读写主控制器的东西（当前目录、日志面板、设置……），所以创建时把主控制器传进来，
存成 self._host（host = 「宿主」，也就是主控制器）。
注意 host.state 会在「清空界面」时整个换成新的，所以这里每次都现取 self._host.state，不提前存一份。
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QMessageBox

from models.sync_options import SYNC_MODE_UI
from utils.path_matcher import find_same_name_folder, folder_names_match, normalize_path, suggest_target_folder

if TYPE_CHECKING:
    # 只给代码编辑器做类型提示用，运行时不会真的导入（避免两个文件互相导入）
    from controllers.main_controller import MainController


class TargetGuard:
    """目标目录防错。用法：在主控制器里 self.target_guard = TargetGuard(self)。"""

    def __init__(self, host: "MainController") -> None:
        self._host = host
        # 来源和目标不同名时，推测出的「正确目标文件夹」路径；点目标框里的修正链接就用它
        self.suggestion = ""

    # ---------------- 几个简写，让下面的代码短一点 ----------------
    def _log(self, message: str, level: str) -> None:
        """写一条日志到底部的日志面板。"""
        self._host.transfer_panel.append_log(message, level)

    def _is_ui_mode(self) -> bool:
        """当前是不是 UI 资源模式（这个模式按文件名跨目录匹配，不做文件夹名检查）。"""
        return self._host.state.sync_options.mode == SYNC_MODE_UI

    # ---------------- 1. 换来源时自动找同名目标 ----------------
    def auto_match(self, source_path: str, current_target: str) -> str:
        """在目标那边找和来源最后一级同名的文件夹；找不到就保留原目标。返回最终的目标路径。"""
        name = Path(source_path).name
        if not name:
            return current_target
        # 按顺序在这几个地方找：当前目标的上一级 → 记住的目标根目录 → 当前目标本身
        roots: list[str] = []
        if current_target:
            roots.append(normalize_path(str(Path(current_target).parent)))
        remembered_root = self._host.settings.target_root()
        if remembered_root and remembered_root not in roots:
            roots.append(remembered_root)
        # 当前目标本身也查一下：目标若是「装着所有角色的总目录」，同名角色文件夹就在它里面
        if current_target:
            current_root = normalize_path(current_target)
            if current_root not in roots:
                roots.append(current_root)
        matched = find_same_name_folder(name, *roots)
        if matched:
            normalized = normalize_path(matched)
            if normalized != current_target:
                self._log(f"已自动匹配目标文件夹: {normalized}", "info")
            return normalized
        if roots:
            self._log(f"目标目录下未找到同名文件夹“{name}”，已保留原目标。", "warning")
        else:
            self._log("目标为空，无法自动匹配同名文件夹；请先手动选择一次目标目录。", "warning")
        return current_target

    def remember_target_root(self, target_path: str) -> None:
        """用户手动换了目标时，记住它的上一级目录，下次自动匹配时到那里去找。"""
        if target_path and Path(target_path).parent.is_dir():
            self._host.settings.save_target_root(normalize_path(str(Path(target_path).parent)))

    # ---------------- 2. 不同名时报警 ----------------
    def name_mismatch(self) -> tuple[str, str] | None:
        """动作/图集模式下，来源和目标文件夹名不同时返回 (来源名, 目标名)；同名或无法比较时返回 None。"""
        if self._is_ui_mode():
            return None
        source = self._host.state.left_root_path or ""
        target = self._host.state.right_root_path or ""
        if folder_names_match(source, target):
            return None
        return Path(source).name, Path(target).name

    def update_warning(self) -> None:
        """不同名时在目标框右上角显示红色警告和修正链接；同名时清除警告。"""
        field = self._host.source_target_bar.target_field
        mismatch = self.name_mismatch()
        if mismatch is None:
            self.suggestion = ""
            field.set_warning("")
            return
        source_name, target_name = mismatch
        state = self._host.state
        suggestion = suggest_target_folder(state.left_root_path, state.right_root_path)
        self.suggestion = suggestion
        if suggestion and Path(suggestion).is_dir():
            # 同名文件夹其实已经存在（比如手动选了总目录），点一下就切过去
            link_text = f"切换到「{source_name}」"
            detail = f"点击链接把目标切换到：\n{suggestion}"
        elif suggestion:
            # 同名文件夹还不存在：多半是新角色，点一下新建空文件夹并切过去
            link_text = f"新建「{source_name}」"
            detail = f"可能是新角色。点击链接会新建空文件夹并把目标切换过去：\n{suggestion}"
        else:
            link_text = ""
            detail = ""
        field.set_warning(
            f"与来源「{source_name}」不同名",
            link_text,
            tooltip=f"来源文件夹是「{source_name}」，目标文件夹是「{target_name}」，目标可能选错了。\n{detail}".strip(),
        )

    # ---------------- 3. 点修正链接 ----------------
    def apply_suggestion(self) -> None:
        """点击目标框里的修正链接：同名文件夹不存在就先新建，再把目标切换过去。"""
        host = self._host
        suggestion = self.suggestion
        if not suggestion or host._scan_in_progress or host._transfer_in_progress:
            return
        folder = Path(suggestion)
        if not folder.is_dir():
            try:
                # 只新建这一层空文件夹（parents=False：上一级必须已经存在，避免误建一长串目录）。
                # 在 SVN 里它属于「未加入版本控制」，不提交就不会影响别人。
                folder.mkdir(parents=False, exist_ok=True)
            except OSError as exc:
                self._log(f"新建目标文件夹失败: {suggestion}（{exc}）", "error")
                QMessageBox.warning(host.window, "新建失败", f"无法新建目标文件夹：\n{suggestion}\n\n{exc}")
                return
            self._log(f"已新建目标文件夹: {suggestion}", "info")
        source = host.state.left_root_path
        host.source_target_bar.set_paths(source, suggestion)
        host.on_paths_changed(source, suggestion)

    # ---------------- 4. 常用目录自动进入同名子文件夹 ----------------
    def descend_to_same_name(self, source_path: str, target_root: str) -> str:
        """在 target_root 里找和来源同名的文件夹；找到就返回它，找不到原样返回 target_root。"""
        if not source_path or self._is_ui_mode():
            return target_root
        if folder_names_match(source_path, target_root):
            # 已经同名，不用再往里找（否则可能误进更深处的同名文件夹）
            return target_root
        matched = find_same_name_folder(Path(source_path).name, target_root)
        if not matched:
            return target_root
        matched = normalize_path(matched)
        self._log(f"已在常用目录中找到同名文件夹: {matched}", "info")
        return matched
