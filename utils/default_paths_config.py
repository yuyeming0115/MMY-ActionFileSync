"""外部默认路径配置读取（团队可通过 default_paths.json 预置备份与常用目录，不在代码里写死个人路径）。"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from utils.path_matcher import normalize_path

DEFAULT_PATHS_CONFIG_FILENAME = "default_paths.json"


@dataclass(frozen=True)
class ExternalPathDefaults:
    """从外部 default_paths.json 解析出的默认路径配置。"""

    backup_dir: str = ""
    pinned_targets: tuple[str, ...] = ()
    source_file: str = ""


def candidate_config_paths() -> list[Path]:
    """返回外部配置文件候选位置（打包运行查 exe 同级目录，源码运行查项目根目录）。"""
    if getattr(sys, "frozen", False):
        return [Path(sys.executable).resolve().parent / DEFAULT_PATHS_CONFIG_FILENAME]
    return [Path(__file__).resolve().parent.parent / DEFAULT_PATHS_CONFIG_FILENAME]


def _candidate_config_strs() -> list[str]:
    """用 os.path 生成候选路径，避免 Windows 单测 mock os.name='posix' 时实例化 Path 报错。"""
    if getattr(sys, "frozen", False):
        base = os.path.dirname(os.path.abspath(sys.executable))
    else:
        base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return [os.path.join(base, DEFAULT_PATHS_CONFIG_FILENAME)]


def _normalize_str(path: str) -> str:
    return os.path.normpath(path).replace("\\", "/")


def load_external_defaults(config_path: str | Path | None = None) -> ExternalPathDefaults:
    """安全加载外部 default_paths.json；文件缺失或格式损坏时返回空默认值。"""
    target_str = ""
    if config_path is not None:
        candidate = os.fspath(config_path)
        if os.path.isfile(candidate):
            target_str = candidate
    else:
        try:
            candidates = [os.fspath(p) for p in candidate_config_paths()]
        except NotImplementedError:
            candidates = _candidate_config_strs()
        for candidate in candidates:
            if os.path.isfile(candidate):
                target_str = candidate
                break

    if not target_str:
        return ExternalPathDefaults()

    try:
        with open(target_str, "r", encoding="utf-8") as handle:
            parsed = json.load(handle)
    except (OSError, ValueError, TypeError):
        return ExternalPathDefaults()
    if not isinstance(parsed, dict):
        return ExternalPathDefaults()

    backup_dir = ""
    raw_backup = parsed.get("backup_dir")
    if isinstance(raw_backup, str):
        text = raw_backup.strip()
        if text and os.path.isabs(text):
            backup_dir = _normalize_str(text)

    pinned: list[str] = []
    seen: set[str] = set()
    raw_pinned = parsed.get("pinned_targets")
    if isinstance(raw_pinned, list):
        for item in raw_pinned:
            if not isinstance(item, str):
                continue
            cleaned = item.strip()
            if not cleaned:
                continue
            normalized = _normalize_str(cleaned)
            if not normalized:
                continue
            key = normalized.casefold()
            if key in seen:
                continue
            seen.add(key)
            pinned.append(normalized)

    return ExternalPathDefaults(
        backup_dir=backup_dir,
        pinned_targets=tuple(pinned),
        source_file=_normalize_str(target_str),
    )


def platform_default_backup_dir() -> str:
    """返回跨平台通用的默认备份目录（当前用户 Documents 下的独立目录）。"""
    try:
        return normalize_path(str(Path.home() / "Documents" / "MMY-ActionFileSync-Backups"))
    except NotImplementedError:
        # Windows 单元测试 mock os.name="posix" 时，Path 会因尝试实例化 PosixPath 而抛错
        home_dir = os.path.expanduser("~").replace("\\", "/").rstrip("/")
        return f"{home_dir}/Documents/MMY-ActionFileSync-Backups"


def resolve_default_backup_dir(config_path: str | Path | None = None) -> str:
    """优先使用外部 default_paths.json 指定的 backup_dir，否则回落系统默认备份目录。"""
    external = load_external_defaults(config_path)
    return external.backup_dir or platform_default_backup_dir()


def resolve_default_pinned_targets(config_path: str | Path | None = None) -> list[str]:
    """优先使用外部 default_paths.json 指定的常用目录；未配置时返回空列表。"""
    return list(load_external_defaults(config_path).pinned_targets)
