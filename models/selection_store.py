"""勾选状态仓库：整个程序里「勾选了哪些文件要传输」只存在这里一份。

为什么要单独做一个仓库：
以前勾选状态存了两份——控制器的 AppState 里一份，动作清单 ActionDiffPanel 里一份，
靠信号互相同步。以后要加「动作 × 朝向矩阵」，又会多一个地方要读写勾选，
份数越多越容易不一致（比如清单显示勾了，实际传输时却没带上）。
现在只保留这一份，清单、控制器（以后还有矩阵）都读写同一个对象。

这个文件不依赖 Qt 界面，可以单独测试（见 tests/test_selection_store.py）。

两个概念：
- 可勾选范围（eligible）：这次扫描后「能传输」的文件，只有它们能被勾选。
- 已勾选（selected）：用户实际勾上的文件，永远是可勾选范围的一部分。
"""

from __future__ import annotations

from typing import Iterable

# state_of() 的三种结果：一个都没勾 / 勾了一部分 / 全勾了
NONE = "none"
PARTIAL = "partial"
ALL = "all"


def _as_set(paths: Iterable[str] | str) -> set[str]:
    """把传进来的路径统一变成 set。

    防止误传单个字符串：set("abc") 会被拆成 {"a", "b", "c"}，所以单个字符串要包成一个元素。
    """
    if isinstance(paths, str):
        return {paths}
    return set(paths)


class SelectionStore:
    """保存「勾选了哪些文件」。所有路径都是相对路径，例如 "SE/attack/0017.png"。"""

    def __init__(self) -> None:
        self._eligible: set[str] = set()  # 可勾选范围
        self._selected: set[str] = set()  # 已勾选

    # ---------------- 读 ----------------
    @property
    def paths(self) -> set[str]:
        """已勾选的文件。返回的是副本，改它不会影响仓库；要修改请用下面的方法。"""
        return set(self._selected)

    @property
    def eligible(self) -> set[str]:
        """可勾选范围（副本）。"""
        return set(self._eligible)

    @property
    def count(self) -> int:
        """已勾选的文件数。"""
        return len(self._selected)

    def contains(self, path: str) -> bool:
        """某个文件有没有被勾选。在循环里判断时用它，比每次取 paths 副本快得多。"""
        return path in self._selected

    def count_in(self, paths: Iterable[str]) -> int:
        """给定的这些文件里，有几个被勾选了。"""
        return sum(1 for path in _as_set(paths) if path in self._selected)

    def state_of(self, paths: Iterable[str]) -> str:
        """一组文件（比如一个动作的全部帧）的勾选情况：NONE / PARTIAL / ALL。

        界面上的「父级三态复选框」就靠它：全勾 = ☑，勾了一部分 = ▣，一个没勾 = ☐。
        这组文件为空时返回 NONE。
        """
        group = _as_set(paths)
        picked = len(group & self._selected)
        if not group or picked == 0:
            return NONE
        if picked == len(group):
            return ALL
        return PARTIAL

    # ---------------- 写 ----------------
    def set_eligible(self, paths: Iterable[str]) -> None:
        """设置可勾选范围（每次扫描完调用）。已勾选但不在新范围里的文件会被自动去掉。"""
        self._eligible = _as_set(paths)
        self._selected &= self._eligible

    def replace(self, paths: Iterable[str]) -> None:
        """把勾选整体换成 paths；不在可勾选范围里的会被忽略。"""
        self._selected = _as_set(paths) & self._eligible

    def add(self, paths: Iterable[str]) -> None:
        """在原有勾选基础上再勾上 paths；不在可勾选范围里的会被忽略。"""
        self._selected |= _as_set(paths) & self._eligible

    def remove(self, paths: Iterable[str]) -> None:
        """取消勾选 paths；本来就没勾的不受影响。"""
        self._selected -= _as_set(paths)

    def toggle(self, paths: Iterable[str]) -> None:
        """切换一组文件：如果已经全勾了就全部取消，否则全部勾上（空格键批量勾选用的就是它）。"""
        group = _as_set(paths) & self._eligible
        if not group:
            return
        if group <= self._selected:  # <= 表示「group 里的每一个都在已勾选里」
            self._selected -= group
        else:
            self._selected |= group

    def clear(self) -> None:
        """全部取消勾选（可勾选范围不变）。"""
        self._selected.clear()
