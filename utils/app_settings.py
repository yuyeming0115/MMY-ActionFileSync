"""程序设置的统一读写入口：所有「记住」的东西都从这里读、往这里写。

以前的问题：
窗口大小、预览参数、最近目录、常用目录、备份设置、列宽……分散在 4 个文件、20 多处，
每处都直接写 settings.value("某个键名")。同一个键名要在好几处手打，打错一个字母就读不到；
读出来的值还要各自处理类型（QSettings 读回来的经常是字符串，比如 "true"、"100"），
各处写法不一样，容易出现有的地方处理了、有的地方没处理。

现在：
- 键名只在本文件里写一次（下面的 KEY_ 常量）。
- 类型转换只写一次（下面的 parse_bool / parse_int / as_str_list）。
- 其他文件只调用 AppSettings 的方法，例如 settings.preview_zoom()、settings.save_last_paths(...)。

键名和以前完全一样，所以升级后旧的设置照样能读到。
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from PySide6.QtCore import QByteArray, QSettings

from models.sync_options import SYNC_MODE_AUTO, SYNC_MODE_UI, UI_MATCH_FILENAME, UI_MATCH_RELATIVE, SyncOptions
from utils.app_info import create_app_settings
from utils.path_matcher import normalize_path
from utils.pinned_paths import load_pinned_paths, serialize_pinned_paths
from utils.transfer_history import default_history_path
from utils.workspace_presets import WorkspacePreset, load_workspace_presets, serialize_workspace_presets

# ---------------- 键名（只在这里写一次） ----------------
KEY_WINDOW_GEOMETRY = "window/geometry"          # 窗口位置和大小
KEY_WINDOW_SPLITTER = "window/splitter"          # 左右分栏比例
KEY_PREVIEW_ZOOM = "preview/zoom"                # 预览缩放百分比
KEY_PREVIEW_OFFSET_Y = "preview/offset_y"        # 预览 Y 位移
KEY_COMPASS_VISIBLE = "preview/compass_visible"  # 是否显示朝向罗盘
KEY_LAST_SOURCE = "paths/source"                 # 上次的来源目录
KEY_LAST_TARGET = "paths/target"                 # 上次的目标目录
KEY_TARGET_ROOT = "paths/target_root"            # 目标根目录（自动匹配同名文件夹时用）
KEY_PINNED_TARGETS = "paths/pinned_target_json"  # 右侧常用目录（JSON 文本）
KEY_WORKSPACE_PRESETS = "paths/workspace_presets_json"  # 完整工作预设（来源+目标+模式，JSON）
KEY_SYNC_MODE = "sync/mode"                      # 动作/图集 或 UI 资源 模式
KEY_UI_MATCH_STRATEGY = "sync/uiMatchStrategy"   # UI 资源：按相对路径还是按文件名匹配
KEY_UI_OVERWRITE_ONLY = "sync/uiOverwriteOnly"   # UI 资源：只覆盖已有文件
KEY_UI_INCLUDE_NON_IMAGES = "sync/uiIncludeNonImages"  # UI 资源：包含非图片文件
KEY_BACKUP_ENABLED = "transfer/autoBackupEnabled"  # 覆盖前备份开关
KEY_BACKUP_DIR = "transfer/backupDir"              # 备份目录
KEY_TRANSFER_PREVIEW_COLUMNS = "transferPreview/columnWidths"  # 传输确认窗口列宽
KEY_REDUNDANCY_COLUMNS = "redundancyDialog/columnWidths"        # 冗余帧扫描窗口列宽
KEY_TRANSFER_HISTORY_COLUMNS = "transferHistory/columnWidths"   # 传输历史窗口列宽
KEY_FIRST_RUN_COMPLETED = "app/firstRunCompleted"               # 是否已完成首次启动默认路径引导
_RECENT_PREFIX = "paths/recent_"        # 最近目录：paths/recent_source、paths/recent_target
_REDUNDANCY_PREFIX = "redundancy/"      # 冗余帧扫描：directions、keepActions、backupRoot、lastRoot

RECENT_LIMIT = 10  # 最近目录最多记几条


# ---------------- 类型转换（只写一次） ----------------
def parse_bool(value: object, default: bool) -> bool:
    """把读回来的值变成 True/False。QSettings 经常把布尔值存成字符串 "true"/"false"。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"true", "1", "yes"}:
        return True
    if text in {"false", "0", "no"}:
        return False
    return default


def parse_int(value: object, default: int) -> int:
    """把读回来的值变成整数；读不出来（比如被改坏了）就用默认值，而不是让程序报错。"""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def as_str_list(value: object) -> list[str]:
    """把读回来的值变成字符串列表。

    QSettings 有个坑：只存了 1 个元素的列表，读回来可能变成一个字符串，
    直接 list("abc") 会被拆成 ["a", "b", "c"]，这里统一处理掉。
    """
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    try:
        return [str(item) for item in value if item]  # type: ignore[union-attr]
    except TypeError:
        return []


class AppSettings:
    """程序设置。用法：settings = AppSettings()，然后调用下面的方法。"""

    def __init__(self, qsettings: QSettings | None = None) -> None:
        # 一般不用传参数；测试时可以传入一个指向临时文件的 QSettings
        self._qs = qsettings if qsettings is not None else create_app_settings()

    @property
    def qsettings(self) -> QSettings:
        """底层的 QSettings 对象。只在特殊情况下用，平时请用下面的方法。"""
        return self._qs

    def sync(self) -> None:
        """立刻把设置写到磁盘（平时 Qt 会自己找时机写，关键时刻手动写一次更保险）。"""
        self._qs.sync()

    def clear(self) -> None:
        """清空所有设置（主要给测试用）。"""
        self._qs.clear()

    # ================= 窗口和预览 =================
    def window_geometry(self) -> QByteArray | None:
        value = self._qs.value(KEY_WINDOW_GEOMETRY)
        return value if isinstance(value, QByteArray) else None

    def window_splitter(self) -> QByteArray | None:
        value = self._qs.value(KEY_WINDOW_SPLITTER)
        return value if isinstance(value, QByteArray) else None

    def preview_zoom(self) -> int:
        return parse_int(self._qs.value(KEY_PREVIEW_ZOOM, 100), 100)

    def preview_offset_y(self) -> int:
        return parse_int(self._qs.value(KEY_PREVIEW_OFFSET_Y, 50), 50)

    def compass_visible(self) -> bool:
        return parse_bool(self._qs.value(KEY_COMPASS_VISIBLE, True), True)

    def save_window_state(
        self, *, geometry: QByteArray, splitter: QByteArray, zoom: int, offset_y: int, compass_visible: bool
    ) -> None:
        """关闭窗口时一次性保存窗口大小、分栏比例和预览参数。"""
        self._qs.setValue(KEY_WINDOW_GEOMETRY, geometry)
        self._qs.setValue(KEY_WINDOW_SPLITTER, splitter)
        self._qs.setValue(KEY_PREVIEW_ZOOM, int(zoom))
        self._qs.setValue(KEY_PREVIEW_OFFSET_Y, int(offset_y))
        self._qs.setValue(KEY_COMPASS_VISIBLE, bool(compass_visible))
        self._qs.sync()

    # ================= 目录 =================
    def last_paths(self) -> tuple[str, str]:
        """上次使用的 (来源目录, 目标目录)。"""
        source = normalize_path(str(self._qs.value(KEY_LAST_SOURCE, "") or ""))
        target = normalize_path(str(self._qs.value(KEY_LAST_TARGET, "") or ""))
        return source, target

    def save_last_paths(self, source: str, target: str) -> None:
        """选了目录就马上保存，这样程序意外关闭也不会忘记。"""
        self._qs.setValue(KEY_LAST_SOURCE, source)
        self._qs.setValue(KEY_LAST_TARGET, target)
        self._qs.sync()

    def target_root(self) -> str:
        return str(self._qs.value(KEY_TARGET_ROOT, "") or "")

    def save_target_root(self, path: str) -> None:
        self._qs.setValue(KEY_TARGET_ROOT, path)

    def recent_paths(self, role: str) -> list[str]:
        """最近使用的目录，最新的在前。role 是 "source"（来源）或 "target"（目标）。"""
        return as_str_list(self._qs.value(f"{_RECENT_PREFIX}{role}", []))

    def add_recent_path(self, role: str, path: str) -> None:
        """把目录放到最近列表的最前面（重复的会先去掉），最多保留 RECENT_LIMIT 条。"""
        if not path:
            return
        recent = [item for item in self.recent_paths(role) if item != path]
        recent.insert(0, path)
        self._qs.setValue(f"{_RECENT_PREFIX}{role}", recent[:RECENT_LIMIT])

    def pinned_targets(self) -> list[str]:
        """右侧常用目录。从没设置过时返回内置的默认目录（见 utils/pinned_paths.py）。"""
        return load_pinned_paths(self._qs.value(KEY_PINNED_TARGETS, None))

    def save_pinned_targets(self, paths: Sequence[str]) -> None:
        # 存成 JSON 文本，避免 QSettings 把空列表、单元素列表读回来变成别的类型
        self._qs.setValue(KEY_PINNED_TARGETS, serialize_pinned_paths(paths))
        self._qs.sync()

    def workspace_presets(self) -> list[WorkspacePreset]:
        """工作预设（来源 + 目标 + 模式一体）。"""
        return load_workspace_presets(self._qs.value(KEY_WORKSPACE_PRESETS, None))

    def save_workspace_presets(self, presets: Sequence[WorkspacePreset]) -> None:
        self._qs.setValue(KEY_WORKSPACE_PRESETS, serialize_workspace_presets(presets))
        self._qs.sync()

    # ================= 同步模式 =================
    def sync_options(self) -> SyncOptions:
        """读回同步模式设置；值不认识（比如被改坏了）就用默认值。"""
        mode = str(self._qs.value(KEY_SYNC_MODE, SYNC_MODE_AUTO) or SYNC_MODE_AUTO)
        if mode not in {SYNC_MODE_AUTO, SYNC_MODE_UI}:
            mode = SYNC_MODE_AUTO
        strategy = str(self._qs.value(KEY_UI_MATCH_STRATEGY, UI_MATCH_RELATIVE) or UI_MATCH_RELATIVE)
        if strategy not in {UI_MATCH_RELATIVE, UI_MATCH_FILENAME}:
            strategy = UI_MATCH_RELATIVE
        return SyncOptions(
            mode=mode,
            ui_match_strategy=strategy,
            ui_overwrite_only=parse_bool(self._qs.value(KEY_UI_OVERWRITE_ONLY, True), True),
            ui_include_non_images=parse_bool(self._qs.value(KEY_UI_INCLUDE_NON_IMAGES, False), False),
        )

    def save_sync_options(self, options: SyncOptions) -> None:
        self._qs.setValue(KEY_SYNC_MODE, options.mode)
        self._qs.setValue(KEY_UI_MATCH_STRATEGY, options.ui_match_strategy)
        self._qs.setValue(KEY_UI_OVERWRITE_ONLY, bool(options.ui_overwrite_only))
        self._qs.setValue(KEY_UI_INCLUDE_NON_IMAGES, bool(options.ui_include_non_images))
        self._qs.sync()

    # ================= 覆盖前备份 =================
    def backup_config(self, default_dir: str) -> tuple[bool, str]:
        """读回 (是否开启备份, 备份目录)。

        default_dir 是从没设置过备份目录时用的默认值。
        注意：用户如果特意把目录清空了，这里返回空字符串，不会偷偷换回默认目录。
        """
        enabled = parse_bool(self._qs.value(KEY_BACKUP_ENABLED, True), True)
        if self._qs.contains(KEY_BACKUP_DIR):
            raw = str(self._qs.value(KEY_BACKUP_DIR, "") or "").strip()
            backup_dir = normalize_path(raw) if raw else ""
        else:
            backup_dir = default_dir
        return enabled, backup_dir

    def save_backup_config(self, enabled: bool, backup_dir: str, *, sync: bool = True) -> None:
        """保存备份设置。sync=False 用在用户正在打字时：先记在内存里，打完再写盘。"""
        raw = (backup_dir or "").strip()
        self._qs.setValue(KEY_BACKUP_ENABLED, bool(enabled))
        self._qs.setValue(KEY_BACKUP_DIR, normalize_path(raw) if raw else "")
        if sync:
            self._qs.sync()

    # ================= 表格列宽 =================
    def column_widths(self, key: str, count: int, default: Sequence[int]) -> list[int]:
        """读回某个表格的列宽。列数不对或者有不合理的值，就用默认列宽。"""
        try:
            widths = [int(value) for value in as_str_list(self._qs.value(key))]
        except (TypeError, ValueError):
            widths = []
        if len(widths) == count and all(width > 0 for width in widths):
            return widths
        return list(default)

    def save_column_widths(self, key: str, widths: Sequence[int]) -> None:
        self._qs.setValue(key, [int(width) for width in widths])

    # ================= 冗余帧扫描 =================
    def redundancy_text(self, name: str, default: str = "") -> str:
        """冗余帧扫描窗口的设置。name：directions / keepActions / backupRoot / lastRoot。"""
        return str(self._qs.value(f"{_REDUNDANCY_PREFIX}{name}", default) or default)

    def save_redundancy_text(self, name: str, value: str) -> None:
        self._qs.setValue(f"{_REDUNDANCY_PREFIX}{name}", value)

    # ================= 传输历史 =================
    def history_file_path(self) -> Path:
        """返回传输历史 JSON 路径；测试使用临时 IniFormat 时放在同目录，避免污染真实用户记录。"""
        if self._qs.format() == QSettings.IniFormat and self._qs.fileName():
            return Path(self._qs.fileName()).parent / "transfer_history.json"
        return default_history_path()

    # ================= 首次启动引导 =================
    def first_run_completed(self) -> bool:
        """是否已完成首次默认路径配置引导。"""
        return parse_bool(self._qs.value(KEY_FIRST_RUN_COMPLETED, False), False)

    def set_first_run_completed(self, completed: bool = True, *, sync: bool = True) -> None:
        """记录首次默认路径引导已完成（跳过后也不再重复打扰）。"""
        self._qs.setValue(KEY_FIRST_RUN_COMPLETED, bool(completed))
        if sync:
            self._qs.sync()

    def needs_first_run_setup(self) -> bool:
        """仅真正全新启动时返回 True；升级老用户若已有备份/常用/目标路径记录则不打扰。"""
        if self.first_run_completed():
            return False
        if (
            self._qs.contains(KEY_BACKUP_DIR)
            or self._qs.contains(KEY_PINNED_TARGETS)
            or self._qs.contains(KEY_LAST_TARGET)
        ):
            return False
        return True
