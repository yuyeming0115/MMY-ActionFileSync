"""从传输历史记录与备份 zip 安全回滚目标目录文件（纯 Python，不依赖 Qt）。"""

from __future__ import annotations

import json
import os
import shutil
import sys
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from utils.transfer_history import TransferHistoryEntry


@dataclass(frozen=True)
class RollbackResult:
    """单次回滚执行的明细统计。"""

    restored_files: tuple[str, ...] = ()
    removed_added_files: tuple[str, ...] = ()
    missing_added_files: tuple[str, ...] = ()
    failed_items: tuple[tuple[str, str], ...] = ()

    @property
    def restored_count(self) -> int:
        return len(self.restored_files)

    @property
    def removed_count(self) -> int:
        return len(self.removed_added_files)

    @property
    def failed_count(self) -> int:
        return len(self.failed_items)

    @property
    def ok(self) -> bool:
        return not self.failed_items


class RollbackService:
    """根据传输历史与备份 zip 还原被覆盖文件，并按需清理新增文件。"""

    @staticmethod
    def _safe_target_file(right_resolved: Path, raw_rel: str) -> tuple[str, Path]:
        cleaned = (raw_rel or "").strip().replace("\\", "/")
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        if not cleaned:
            raise ValueError(f"不安全的目标文件路径：{raw_rel!r}")
        if cleaned.startswith("/") or ":" in cleaned.split("/", 1)[0]:
            raise ValueError(f"不安全的目标文件路径：{raw_rel}")
        posix = PurePosixPath(cleaned)
        if posix.is_absolute() or ".." in posix.parts:
            raise ValueError(f"目标路径包含非法上级跳转：{raw_rel}")
        rel_path = Path(*posix.parts)
        if rel_path.is_absolute() or rel_path.drive or rel_path.root:
            raise ValueError(f"不安全的目标文件路径：{raw_rel}")

        candidate = (right_resolved / rel_path).resolve()
        if sys.platform == "darwin":
            root_cmp = PurePosixPath(right_resolved.as_posix().casefold())
            cand_cmp = PurePosixPath(candidate.as_posix().casefold())
            inside = cand_cmp != root_cmp and cand_cmp.is_relative_to(root_cmp)
        else:
            inside = candidate != right_resolved and candidate.is_relative_to(right_resolved)
        if not inside:
            raise ValueError(f"路径越界，已拒绝写入或删除：{raw_rel}")
        return posix.as_posix(), candidate

    def inspect_backup_zip(self, zip_path: str) -> tuple[list[str], dict[str, object]]:
        """读取备份 zip 内的文件列表和内置 JSON 备注。"""
        zip_text = (zip_path or "").strip()
        if not zip_text or not Path(zip_text).is_file():
            raise FileNotFoundError(f"找不到备份 zip 文件：{zip_text}")
        with zipfile.ZipFile(zip_text, "r") as zf:
            members = [info.filename for info in zf.infolist() if not info.is_dir()]
            meta: dict[str, object] = {}
            if zf.comment:
                try:
                    decoded = json.loads(zf.comment.decode("utf-8"))
                    if isinstance(decoded, dict):
                        meta = decoded
                except (UnicodeDecodeError, ValueError, TypeError):
                    meta = {}
            return members, meta

    def rollback_entry(
        self,
        entry: TransferHistoryEntry,
        *,
        remove_added: bool = False,
        target_root_override: str = "",
    ) -> RollbackResult:
        """按历史记录还原被覆盖文件；保留备份 zip 本身，绝不删除目录或 .svn。"""
        target_root = (target_root_override or entry.right_root or "").strip()
        if not target_root:
            raise ValueError("目标目录为空，无法执行回滚。")
        target_path = Path(target_root)
        if not target_path.is_absolute():
            raise ValueError(f"目标目录必须是完整绝对路径：{target_root}")
        right_resolved = target_path.resolve()

        zip_text = (entry.backup_zip or "").strip()
        if zip_text and not Path(zip_text).is_file():
            raise FileNotFoundError(f"找不到备份 zip 文件：{zip_text}")
        if not zip_text and not (remove_added and entry.added_files):
            raise ValueError("该条记录没有可用的备份 zip，且未勾选移除新增文件，无法执行回滚。")

        restored: list[str] = []
        removed_added: list[str] = []
        missing_added: list[str] = []
        failed_items: list[tuple[str, str]] = []

        if zip_text:
            with zipfile.ZipFile(zip_text, "r") as zf:
                # 先校验压缩包内全部成员路径合法，再开始写入任何文件（防 Zip-Slip）
                planned: list[tuple[zipfile.ZipInfo, str, Path]] = []
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    rel_posix, candidate = self._safe_target_file(right_resolved, info.filename)
                    planned.append((info, rel_posix, candidate))

                right_resolved.mkdir(parents=True, exist_ok=True)
                for info, rel_posix, candidate in planned:
                    tmp_path = candidate.with_name(f".mmy_rb_{uuid.uuid4().hex[:8]}.tmp")
                    try:
                        candidate.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(info, "r") as src, open(tmp_path, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        os.replace(tmp_path, candidate)
                        restored.append(rel_posix)
                    except OSError as exc:
                        failed_items.append((rel_posix, str(exc)))
                    finally:
                        if tmp_path.exists():
                            try:
                                tmp_path.unlink()
                            except OSError:
                                pass

        if remove_added and entry.added_files:
            case_insensitive = os.name == "nt" or sys.platform == "darwin"
            restored_keys = {
                rel.casefold() if case_insensitive else rel for rel in restored
            }
            for raw_rel in entry.added_files:
                rel_posix, candidate = self._safe_target_file(right_resolved, raw_rel)
                key = rel_posix.casefold() if case_insensitive else rel_posix
                if key in restored_keys:
                    continue
                if candidate.is_file():
                    try:
                        candidate.unlink()
                        removed_added.append(rel_posix)
                    except OSError as exc:
                        failed_items.append((rel_posix, str(exc)))
                else:
                    missing_added.append(rel_posix)

        return RollbackResult(
            restored_files=tuple(restored),
            removed_added_files=tuple(removed_added),
            missing_added_files=tuple(missing_added),
            failed_items=tuple(failed_items),
        )
