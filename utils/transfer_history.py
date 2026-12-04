"""传输历史记录模型与本地 JSON 持久化仓库（纯 Python，不依赖 Qt）。"""

from __future__ import annotations

import json
import os
import sys
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Sequence

from utils.path_matcher import normalize_path

MAX_HISTORY_ENTRIES = 100


def default_history_path() -> Path:
    """返回默认的传输历史 JSON 路径（位于用户本地应用数据目录）。"""
    if os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "MMY-Tools" / "MMY-ActionFileSync" / "transfer_history.json"
    return Path.home() / ".local" / "share" / "MMY-Tools" / "MMY-ActionFileSync" / "transfer_history.json"


def _normalize_rel_paths(values: object) -> tuple[str, ...]:
    """清洗相对路径集合，统一用 POSIX 斜杠并保序去重。"""
    if not isinstance(values, (list, tuple)):
        return ()
    result: list[str] = []
    seen: set[str] = set()
    case_insensitive = os.name == "nt" or sys.platform == "darwin"
    for raw in values:
        text = str(raw or "").strip().replace("\\", "/")
        while text.startswith("./"):
            text = text[2:]
        text = text.rstrip("/")
        if not text:
            continue
        key = text.casefold() if case_insensitive else text
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
    return tuple(result)


def _safe_non_negative_int(value: object, default: int = 0) -> int:
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 0 else default


@dataclass(frozen=True)
class TransferHistoryEntry:
    """单次传输任务的历史快照。"""

    entry_id: str
    timestamp: str
    mode: str
    left_root: str
    right_root: str
    backup_zip: str = ""
    overwritten_files: tuple[str, ...] = ()
    added_files: tuple[str, ...] = ()
    failed_files: tuple[str, ...] = ()
    skipped_count: int = 0
    total_bytes: int = 0
    rolled_back_at: str = ""
    rollback_note: str = ""

    @property
    def success_count(self) -> int:
        return len(self.overwritten_files) + len(self.added_files)

    @property
    def has_backup_zip(self) -> bool:
        return bool(self.backup_zip) and Path(self.backup_zip).is_file()

    @property
    def target_name(self) -> str:
        name = Path(self.right_root).name
        return name or self.right_root

    @property
    def all_transferred_files(self) -> tuple[str, ...]:
        return self.overwritten_files + self.added_files

    def to_dict(self) -> dict[str, object]:
        return {
            "entry_id": self.entry_id,
            "timestamp": self.timestamp,
            "mode": self.mode,
            "left_root": normalize_path(self.left_root),
            "right_root": normalize_path(self.right_root),
            "backup_zip": normalize_path(self.backup_zip) if self.backup_zip else "",
            "overwritten_files": list(self.overwritten_files),
            "added_files": list(self.added_files),
            "failed_files": list(self.failed_files),
            "skipped_count": self.skipped_count,
            "total_bytes": self.total_bytes,
            "rolled_back_at": self.rolled_back_at,
            "rollback_note": self.rollback_note,
        }

    @classmethod
    def from_dict(cls, raw: object) -> TransferHistoryEntry | None:
        if not isinstance(raw, dict):
            return None
        entry_id = str(raw.get("entry_id") or "").strip()
        timestamp = str(raw.get("timestamp") or "").strip()
        right_root = normalize_path(str(raw.get("right_root") or "").strip())
        if not entry_id or not timestamp or not right_root:
            return None
        left_root = normalize_path(str(raw.get("left_root") or "").strip())
        backup_raw = str(raw.get("backup_zip") or "").strip()
        backup_zip = normalize_path(backup_raw) if backup_raw else ""
        mode = str(raw.get("mode") or "auto").strip() or "auto"
        return cls(
            entry_id=entry_id,
            timestamp=timestamp,
            mode=mode,
            left_root=left_root,
            right_root=right_root,
            backup_zip=backup_zip,
            overwritten_files=_normalize_rel_paths(raw.get("overwritten_files")),
            added_files=_normalize_rel_paths(raw.get("added_files")),
            failed_files=_normalize_rel_paths(raw.get("failed_files")),
            skipped_count=_safe_non_negative_int(raw.get("skipped_count"), 0),
            total_bytes=_safe_non_negative_int(raw.get("total_bytes"), 0),
            rolled_back_at=str(raw.get("rolled_back_at") or "").strip(),
            rollback_note=str(raw.get("rollback_note") or "").strip(),
        )


class TransferHistoryStore:
    """传输历史 JSON 文件仓库：原子写盘、新到旧排序、按上限裁剪。"""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        max_entries: int = MAX_HISTORY_ENTRIES,
    ) -> None:
        self._path = Path(path) if path is not None else default_history_path()
        self._max_entries = max(1, int(max_entries))

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> list[TransferHistoryEntry]:
        if not self._path.is_file():
            return []
        try:
            text = self._path.read_text(encoding="utf-8")
            parsed = json.loads(text)
        except (OSError, ValueError, TypeError):
            return []
        if not isinstance(parsed, list):
            return []
        entries: list[TransferHistoryEntry] = []
        seen_ids: set[str] = set()
        for item in parsed:
            entry = TransferHistoryEntry.from_dict(item)
            if entry is None or entry.entry_id in seen_ids:
                continue
            seen_ids.add(entry.entry_id)
            entries.append(entry)
            if len(entries) >= self._max_entries:
                break
        return entries

    def save(self, entries: Sequence[TransferHistoryEntry]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        limited = list(entries)[: self._max_entries]
        payload = [entry.to_dict() for entry in limited]
        content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        tmp_path = self._path.with_name(f".{self._path.name}.tmp-{uuid.uuid4().hex[:8]}")
        try:
            # 直接写入 UTF-8 字节，保证 Windows 下也保持纯 LF、无 BOM
            tmp_path.write_bytes(content.encode("utf-8"))
            os.replace(tmp_path, self._path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def append(self, entry: TransferHistoryEntry) -> list[TransferHistoryEntry]:
        existing = [item for item in self.load() if item.entry_id != entry.entry_id]
        updated = [entry, *existing][: self._max_entries]
        self.save(updated)
        return updated

    def mark_rolled_back(
        self,
        entry_id: str,
        rolled_back_at: str,
        note: str = "",
    ) -> TransferHistoryEntry | None:
        entries = self.load()
        updated_entry: TransferHistoryEntry | None = None
        next_entries: list[TransferHistoryEntry] = []
        for item in entries:
            if item.entry_id == entry_id:
                updated_entry = replace(
                    item,
                    rolled_back_at=rolled_back_at.strip(),
                    rollback_note=note.strip(),
                )
                next_entries.append(updated_entry)
            else:
                next_entries.append(item)
        if updated_entry is not None:
            self.save(next_entries)
        return updated_entry

    def remove(self, entry_id: str) -> list[TransferHistoryEntry]:
        entries = self.load()
        remaining = [item for item in entries if item.entry_id != entry_id]
        if len(remaining) != len(entries):
            self.save(remaining)
        return remaining

    def clear(self) -> None:
        self.save([])
