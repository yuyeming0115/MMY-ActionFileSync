from __future__ import annotations

import os
from collections import deque
from pathlib import Path

# 递归兜底时最多访问的目录数，防止目标根目录过大时拖慢 UI 线程
_MAX_VISITED_DIRS = 500


def normalize_path(path: str) -> str:
    """把路径统一成正斜杠风格，保证设置存储与界面显示一致。"""
    if not path:
        return ""
    return str(Path(path)).replace("\\", "/")


def find_same_name_folder(name: str, *roots: str | None, max_depth: int = 3) -> str | None:
    """在若干候选根目录下查找名为 name 的子目录，浅层优先。

    roots 按优先级排列；每个根先直查 root/name，未命中再广度优先向下
    最多 max_depth 层（max_depth=3 即查 root/name、root/*/name、root/*/*/name）。
    隐藏目录（.svn 等）不作为结果也不深入。返回磁盘真实路径，找不到返回 None。
    """
    key = name.casefold()
    if not key:
        return None
    visited = 0
    for root in roots:
        if not root:
            continue
        base = Path(root)
        if not base.is_dir():
            continue
        queue: deque[tuple[Path, int]] = deque([(base, 0)])
        while queue:
            current, depth = queue.popleft()
            try:
                entries = list(os.scandir(current))
            except OSError:
                continue
            visited += 1
            if visited > _MAX_VISITED_DIRS:
                return None
            subdirs: list[tuple[Path, int]] = []
            for entry in entries:
                if not entry.is_dir():
                    continue
                if entry.name.casefold() == key:
                    return entry.path
                if not entry.name.startswith(".") and depth + 1 < max_depth:
                    subdirs.append((Path(entry.path), depth + 1))
            queue.extend(subdirs)
    return None


def folder_names_match(source_path: str, target_path: str) -> bool:
    """判断来源和目标的「最后一级文件夹名」是否相同（不区分大小写）。

    动作/图集模式下，正常情况两边应该同名，例如：
        来源 .../Render_Output/503094  ->  目标 .../角色输出图_版署/503094
    名字不同，往往说明目标选错了：选成了装着所有角色的总目录，或者另一个角色的文件夹。
    任意一边为空时返回 True，意思是「没法比较，先不报警」。
    """
    source_name = Path(source_path).name.casefold() if source_path else ""
    target_name = Path(target_path).name.casefold() if target_path else ""
    if not source_name or not target_name:
        return True
    return source_name == target_name


def _child_folder_names(path: Path) -> set[str]:
    """列出某个目录下一级的子文件夹名（统一转小写）；目录读不了就返回空集合。"""
    try:
        return {
            entry.name.casefold()
            for entry in os.scandir(path)
            if entry.is_dir() and not entry.name.startswith(".")
        }
    except OSError:
        return set()


def suggest_target_folder(source_path: str, target_path: str) -> str:
    """来源和目标不同名时，推测「和来源同名的目标文件夹」应该放在哪里。

    思路：看来源和目标的下一级子文件夹有没有重名的（比如两边都有 NW、SE 这些朝向文件夹）。
    - 有重名：说明目标是「另一个角色」的文件夹，新文件夹应该和它并列，放在它的上一级。
        例：目标 .../角色输出图_版署/503122  ->  建议 .../角色输出图_版署/503094
    - 没有重名：说明目标是「装着很多角色的总目录」，新文件夹放在它里面。
        例：目标 .../角色输出图_版署  ->  建议 .../角色输出图_版署/503094
    返回的路径可能还不存在，由调用方决定要不要新建。参数为空时返回空字符串。
    """
    if not source_path or not target_path:
        return ""
    name = Path(source_path).name
    if not name:
        return ""
    target = Path(target_path)
    shared = _child_folder_names(Path(source_path)) & _child_folder_names(target)
    base = target.parent if shared else target
    return normalize_path(str(base / name))
