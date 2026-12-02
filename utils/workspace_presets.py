"""工作预设（来源 + 目标 + 同步模式一体）：Stage 3-3 纯 Python 数据模型与序列化工具。

为什么要把「右侧常用」升级成工作预设：
实际工作流里，切换一套工作环境往往不只是换右侧目标目录，而是
「来源目录 + 目标 SVN 目录 + 动作/UI 模式」一起换（比如切去 UI 版署图标，或切去另一个角色目录）。
把整组保存为工作预设后，从顶部「预设」菜单点一下就能连路径带模式一起切过去。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from models.sync_options import SYNC_MODE_AUTO, SYNC_MODE_UI
from utils.path_matcher import normalize_path

_VALID_MODES = {SYNC_MODE_AUTO, SYNC_MODE_UI}


@dataclass(frozen=True)
class WorkspacePreset:
    """一组完整的工作环境预设：名称 + 来源路径 + 目标路径 + 同步模式。"""

    name: str
    source_path: str
    target_path: str
    mode: str = SYNC_MODE_AUTO


def normalize_preset(preset: WorkspacePreset) -> WorkspacePreset:
    name = (preset.name or "").strip()
    source = normalize_path((preset.source_path or "").strip())
    target = normalize_path((preset.target_path or "").strip())
    mode = preset.mode if preset.mode in _VALID_MODES else SYNC_MODE_AUTO
    return WorkspacePreset(name=name, source_path=source, target_path=target, mode=mode)


def load_workspace_presets(raw_value: object) -> list[WorkspacePreset]:
    """从持久化读取工作预设列表；损坏或格式不对时安全退回空列表。"""
    if raw_value is None:
        return []
    parsed: object = raw_value
    if isinstance(raw_value, str):
        stripped = raw_value.strip()
        if not stripped:
            return []
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return []
    if not isinstance(parsed, list):
        return []

    result: list[WorkspacePreset] = []
    seen_names: set[str] = set()
    for item in parsed:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        name_key = name.casefold()
        if name_key in seen_names:
            continue
        seen_names.add(name_key)
        preset = normalize_preset(
            WorkspacePreset(
                name=name,
                source_path=str(item.get("source_path") or ""),
                target_path=str(item.get("target_path") or ""),
                mode=str(item.get("mode") or SYNC_MODE_AUTO),
            )
        )
        if not preset.source_path and not preset.target_path:
            continue
        result.append(preset)
    return result


def serialize_workspace_presets(presets: Sequence[WorkspacePreset]) -> str:
    payload = [
        {
            "name": item.name,
            "source_path": item.source_path,
            "target_path": item.target_path,
            "mode": item.mode,
        }
        for item in (normalize_preset(p) for p in presets)
        if item.name and (item.source_path or item.target_path)
    ]
    return json.dumps(payload, ensure_ascii=False)


def upsert_workspace_preset(
    presets: Sequence[WorkspacePreset],
    preset: WorkspacePreset,
) -> list[WorkspacePreset]:
    """新增或覆盖同名工作预设（名称大小写不敏感去重）。"""
    clean = normalize_preset(preset)
    if not clean.name or (not clean.source_path and not clean.target_path):
        return [normalize_preset(p) for p in presets]
    key = clean.name.casefold()
    updated: list[WorkspacePreset] = []
    replaced = False
    for existing in presets:
        norm = normalize_preset(existing)
        if norm.name.casefold() == key:
            updated.append(clean)
            replaced = True
        else:
            updated.append(norm)
    if not replaced:
        updated.append(clean)
    return updated


def remove_workspace_preset(
    presets: Sequence[WorkspacePreset],
    name: str,
) -> tuple[list[WorkspacePreset], bool]:
    target_key = (name or "").strip().casefold()
    if not target_key:
        return [normalize_preset(p) for p in presets], False
    updated = [normalize_preset(p) for p in presets if (p.name or "").strip().casefold() != target_key]
    return updated, len(updated) != len(presets)


def default_preset_name(source_path: str, target_path: str, mode: str) -> str:
    """根据当前来源/目标与模式生成简短好认的默认预设名。"""
    source_leaf = Path(normalize_path(source_path)).name if source_path else ""
    target_leaf = Path(normalize_path(target_path)).name if target_path else ""
    prefix = "[UI] " if mode == SYNC_MODE_UI else ""
    if source_leaf and target_leaf:
        if source_leaf.casefold() == target_leaf.casefold():
            return f"{prefix}{target_leaf}"
        return f"{prefix}{source_leaf} → {target_leaf}"
    return f"{prefix}{target_leaf or source_leaf or '未命名预设'}"
