from __future__ import annotations

from dataclasses import dataclass, field

from models.action_diff import ActionDiffItem
from models.compare_result import CompareResult
from models.selection_store import SelectionStore
from models.sync_options import SyncOptions


@dataclass
class AppState:
    left_root_path: str = ""
    right_root_path: str = ""
    compare_result: CompareResult | None = None
    selected_relative_path: str = ""
    action_items: list[ActionDiffItem] = field(default_factory=list)
    # 勾选状态仓库。控制器创建 AppState 时会传入动作清单里的那个，两边共用同一份
    selection: SelectionStore = field(default_factory=SelectionStore)
    sync_options: SyncOptions = field(default_factory=SyncOptions)
    ui_target_overrides: dict[str, str] = field(default_factory=dict)

    # 下面这个属性是为了兼容旧代码：以前勾选存在 AppState.selected_file_paths 里。
    # 现在读它得到的是仓库里勾选的副本；给它赋值等于整体替换勾选。
    @property
    def selected_file_paths(self) -> set[str]:
        return self.selection.paths

    @selected_file_paths.setter
    def selected_file_paths(self, paths) -> None:
        self.selection.replace(paths)
