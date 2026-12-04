"""传输历史持久化（TransferHistoryStore）与安全回滚（RollbackService）的纯 Python 测试。"""

from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path

from models.transfer_job import TransferItem, TransferJob
from services.backup_service import BackupService
from services.rollback_service import RollbackService
from utils.transfer_history import TransferHistoryEntry, TransferHistoryStore


class TransferHistoryStoreTests(unittest.TestCase):
    def test_missing_and_corrupt_json_degrade_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history_path = Path(tmp) / "transfer_history.json"
            store = TransferHistoryStore(history_path)
            self.assertEqual(store.load(), [])

            history_path.write_text("{broken json!!!", encoding="utf-8")
            self.assertEqual(store.load(), [])

            history_path.write_text('[{"bad": 1}, {"entry_id": "ok", "timestamp": "2026-12-04 10:00:00", "right_root": "E:/dst"}]', encoding="utf-8")
            loaded = store.load()
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0].entry_id, "ok")

    def test_append_newest_first_cap_mark_rolled_back_remove_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            history_path = Path(tmp) / "sub" / "history.json"
            store = TransferHistoryStore(history_path, max_entries=2)
            e1 = TransferHistoryEntry(
                entry_id="id-1",
                timestamp="2026-12-04 10:00:00",
                mode="auto",
                left_root=r"D:\src\503094",
                right_root=r"E:\svn\503094",
                backup_zip=r"D:\backup\1.zip",
                overwritten_files=("SE/attack/a_001.png",),
                added_files=("SE/attack/a_002.png",),
                total_bytes=1234,
            )
            e2 = TransferHistoryEntry(
                entry_id="id-2",
                timestamp="2026-12-04 10:01:00",
                mode="ui",
                left_root="D:/src/ui",
                right_root="E:/svn/ui",
                added_files=("btn.png",),
            )
            e3 = TransferHistoryEntry(
                entry_id="id-3",
                timestamp="2026-12-04 10:02:00",
                mode="auto",
                left_root="D:/src/503095",
                right_root="E:/svn/503095",
                overwritten_files=("idle.png",),
            )

            store.append(e1)
            store.append(e2)
            store.append(e3)

            loaded = store.load()
            self.assertEqual([item.entry_id for item in loaded], ["id-3", "id-2"])
            self.assertEqual(loaded[1].added_files, ("btn.png",))

            updated = store.mark_rolled_back("id-2", "2026-12-04 10:05:00", "移除新增 1 个")
            self.assertIsNotNone(updated)
            assert updated is not None
            self.assertEqual(updated.rolled_back_at, "2026-12-04 10:05:00")
            self.assertEqual(updated.rollback_note, "移除新增 1 个")

            reloaded = TransferHistoryStore(history_path, max_entries=2).load()
            self.assertEqual(reloaded[1].rolled_back_at, "2026-12-04 10:05:00")

            remaining = store.remove("id-3")
            self.assertEqual([item.entry_id for item in remaining], ["id-2"])

            store.clear()
            self.assertEqual(store.load(), [])
            raw_bytes = history_path.read_bytes()
            self.assertNotIn(b"\r\n", raw_bytes)
            self.assertFalse(raw_bytes.startswith(b"\xef\xbb\xbf"))


class RollbackServiceTests(unittest.TestCase):
    def test_backup_then_rollback_restores_overwritten_files_and_handles_added(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            dst = root / "dst"
            backup_dir = root / "backups"
            (src / "SE" / "attack").mkdir(parents=True)
            (dst / "SE" / "attack").mkdir(parents=True)
            (dst / ".svn").mkdir(parents=True)
            (dst / ".svn" / "entries").write_bytes(b"svn-meta")

            old_bytes = b"OLD_FRAME_001_DATA"
            new_bytes = b"NEW_FRAME_001_DATA_LONGER"
            added_bytes = b"ADDED_FRAME_002"

            (dst / "SE" / "attack" / "a_001.png").write_bytes(old_bytes)
            (src / "SE" / "attack" / "a_001.png").write_bytes(new_bytes)
            (src / "SE" / "attack" / "a_002.png").write_bytes(added_bytes)

            job = TransferJob(
                items=[
                    TransferItem("SE/attack/a_001.png", str(src / "SE" / "attack" / "a_001.png"), str(dst / "SE" / "attack" / "a_001.png")),
                    TransferItem("SE/attack/a_002.png", str(src / "SE" / "attack" / "a_002.png"), str(dst / "SE" / "attack" / "a_002.png")),
                ]
            )
            outcome = BackupService().backup_before_transfer(str(src), str(dst), str(backup_dir), job)
            self.assertTrue(outcome.created)

            # 模拟已完成覆盖传输与新增文件复制
            (dst / "SE" / "attack" / "a_001.png").write_bytes(new_bytes)
            (dst / "SE" / "attack" / "a_002.png").write_bytes(added_bytes)

            entry = TransferHistoryEntry(
                entry_id="tx-1",
                timestamp="2026-12-04 10:10:00",
                mode="auto",
                left_root=str(src),
                right_root=str(dst),
                backup_zip=outcome.zip_path,
                overwritten_files=("SE/attack/a_001.png",),
                added_files=("SE/attack/a_002.png",),
            )

            service = RollbackService()
            members, meta = service.inspect_backup_zip(outcome.zip_path)
            self.assertEqual(members, ["SE/attack/a_001.png"])
            self.assertEqual(meta.get("file_count"), 1)

            # 默认不删除新增文件
            first = service.rollback_entry(entry, remove_added=False)
            self.assertTrue(first.ok)
            self.assertEqual(first.restored_files, ("SE/attack/a_001.png",))
            self.assertEqual(first.removed_added_files, ())
            self.assertEqual((dst / "SE" / "attack" / "a_001.png").read_bytes(), old_bytes)
            self.assertTrue((dst / "SE" / "attack" / "a_002.png").is_file())
            self.assertTrue(Path(outcome.zip_path).is_file())

            # 勾选同时移除新增文件后：删掉新增文件，但绝不删目录或 .svn
            (dst / "SE" / "attack" / "a_001.png").write_bytes(new_bytes)
            second = service.rollback_entry(entry, remove_added=True)
            self.assertTrue(second.ok)
            self.assertEqual(second.restored_files, ("SE/attack/a_001.png",))
            self.assertEqual(second.removed_added_files, ("SE/attack/a_002.png",))
            self.assertEqual((dst / "SE" / "attack" / "a_001.png").read_bytes(), old_bytes)
            self.assertFalse((dst / "SE" / "attack" / "a_002.png").exists())
            self.assertTrue((dst / ".svn" / "entries").is_file())
            self.assertTrue((dst / "SE" / "attack").is_dir())

    def test_rollback_rejects_missing_zip_and_zip_slip_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dst = root / "dst"
            dst.mkdir()
            outside = root / "outside.txt"
            outside.write_bytes(b"SAFE")

            bad_zip = root / "evil.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("safe.txt", b"ok")
                zf.writestr("../outside.txt", b"PWNED")

            service = RollbackService()
            bad_entry = TransferHistoryEntry(
                entry_id="evil",
                timestamp="2026-12-04 10:20:00",
                mode="auto",
                left_root=str(root / "src"),
                right_root=str(dst),
                backup_zip=str(bad_zip),
                overwritten_files=("safe.txt",),
            )
            with self.assertRaises(ValueError):
                service.rollback_entry(bad_entry)
            self.assertEqual(outside.read_bytes(), b"SAFE")
            self.assertFalse((dst / "safe.txt").exists())

            missing_entry = TransferHistoryEntry(
                entry_id="missing",
                timestamp="2026-12-04 10:21:00",
                mode="auto",
                left_root=str(root / "src"),
                right_root=str(dst),
                backup_zip=str(root / "not_exist.zip"),
                overwritten_files=("a.png",),
            )
            with self.assertRaises(FileNotFoundError):
                service.rollback_entry(missing_entry)

            pure_add_entry = TransferHistoryEntry(
                entry_id="add-only",
                timestamp="2026-12-04 10:22:00",
                mode="auto",
                left_root=str(root / "src"),
                right_root=str(dst),
                backup_zip="",
                added_files=("new.png",),
            )
            with self.assertRaises(ValueError):
                service.rollback_entry(pure_add_entry, remove_added=False)


if __name__ == "__main__":
    unittest.main()
