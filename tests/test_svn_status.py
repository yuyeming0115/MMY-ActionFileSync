"""覆盖前检查 SVN 本地修改：解析、各种跳过情况，以及（装了 svn 时）真实工作副本测试。"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from utils.svn_status import (
    SvnCommitLaunchResult,
    build_tortoise_commit_command,
    check_local_changes,
    find_svn_executable,
    format_tortoise_command_line,
    launch_tortoise_commit,
    normalize_key,
    parse_status_xml,
)

SAMPLE_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<status>
<target path="E:\\svn\\503094">
<entry path="E:\\svn\\503094\\NW\\attack\\attack_001.png">
<wc-status item="modified" props="none" revision="13593"></wc-status>
</entry>
<entry path="E:\\svn\\503094\\NW\\attack\\attack_002.png">
<wc-status item="normal" props="none" tree-conflicted="true" revision="13593"></wc-status>
</entry>
<entry path="E:\\svn\\503094\\NW\\attack\\temp.png">
<wc-status item="unversioned" props="none"></wc-status>
</entry>
</target>
</status>
"""


def _svnadmin_path() -> str | None:
    """svnadmin（建测试仓库用）一般和 svn 放在同一个文件夹。"""
    svn = find_svn_executable()
    if not svn:
        return None
    name = "svnadmin.exe" if os.name == "nt" else "svnadmin"
    candidate = os.path.join(os.path.dirname(svn), name)
    return candidate if os.path.isfile(candidate) else shutil.which("svnadmin")


class SvnStatusParseTests(unittest.TestCase):
    def test_parse_keeps_only_statuses_that_need_warning(self) -> None:
        result = parse_status_xml(SAMPLE_XML)
        modified = normalize_key("E:\\svn\\503094\\NW\\attack\\attack_001.png")
        conflicted = normalize_key("E:\\svn\\503094\\NW\\attack\\attack_002.png")
        unversioned = normalize_key("E:\\svn\\503094\\NW\\attack\\temp.png")
        self.assertEqual(result.get(modified), "已修改未提交")
        # item 是 normal，但 tree-conflicted="true"：按冲突处理
        self.assertEqual(result.get(conflicted), "有冲突")
        # 未加入 SVN 的文件不提醒
        self.assertNotIn(unversioned, result)


class SvnStatusSkipTests(unittest.TestCase):
    """各种「跳过检查」的情况：都不能报错，只返回一句说明。"""

    def test_missing_target_dir_needs_no_check(self) -> None:
        result = check_local_changes(os.path.join(tempfile.gettempdir(), "mmy_not_exist_503094"))
        self.assertTrue(result.available)
        self.assertEqual(result.changes, {})
        self.assertEqual(result.note, "")

    def test_skip_when_svn_not_installed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch(
            "utils.svn_status.find_svn_executable", return_value=None
        ):
            result = check_local_changes(temp_dir)
        self.assertFalse(result.available)
        self.assertIn("未检测到 SVN 命令行工具", result.note)

    def test_skip_when_not_a_working_copy(self) -> None:
        fake = subprocess.CompletedProcess(
            args=["svn"], returncode=1, stdout=b"", stderr=b"svn: warning: W155007: 'X' is not a working copy\n"
        )
        with tempfile.TemporaryDirectory() as temp_dir, patch("utils.svn_status.subprocess.run", return_value=fake):
            result = check_local_changes(temp_dir, svn_path="svn")
        self.assertFalse(result.available)
        self.assertIn("不在 SVN 工作副本", result.note)

    def test_skip_when_svn_too_slow(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir, patch(
            "utils.svn_status.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="svn", timeout=15)
        ):
            result = check_local_changes(temp_dir, svn_path="svn")
        self.assertFalse(result.available)
        self.assertIn("超过", result.note)


@unittest.skipUnless(find_svn_executable() and _svnadmin_path(), "需要安装 svn 和 svnadmin 命令行工具")
class SvnStatusRealWorkingCopyTests(unittest.TestCase):
    """用真实的 svn 建一个临时仓库，验证能查出「已修改未提交」的文件。"""

    def _svn(self, *args: str) -> None:
        subprocess.run([find_svn_executable(), *args, "--non-interactive"], check=True, capture_output=True)

    def test_detects_modified_file_in_real_working_copy(self) -> None:
        # ignore_cleanup_errors：.svn 里有只读文件，Windows 上删除临时目录可能失败，失败就算了
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp_dir:
            base = Path(temp_dir)
            repo = base / "repo"
            subprocess.run([_svnadmin_path(), "create", str(repo)], check=True, capture_output=True)
            wc = base / "wc"
            self._svn("checkout", repo.as_uri(), str(wc))

            frames = wc / "NW" / "attack"
            frames.mkdir(parents=True)
            (frames / "attack_001.png").write_bytes(b"v1")
            (frames / "attack_002.png").write_bytes(b"v1")
            self._svn("add", str(wc / "NW"))
            self._svn("commit", str(wc), "-m", "init")

            # 模拟同事改了 attack_001 但没提交；另外放一个没加入 SVN 的新文件
            (frames / "attack_001.png").write_bytes(b"v2-local-change")
            (frames / "new.png").write_bytes(b"new")

            result = check_local_changes(str(wc))
            self.assertTrue(result.available, result.note)
            self.assertEqual(result.changes.get(normalize_key(frames / "attack_001.png")), "已修改未提交")
            self.assertNotIn(normalize_key(frames / "attack_002.png"), result.changes)
            self.assertNotIn(normalize_key(frames / "new.png"), result.changes)

            # 不是工作副本的普通文件夹：跳过并说明原因
            plain = base / "plain"
            plain.mkdir()
            skipped = check_local_changes(str(plain))
            self.assertFalse(skipped.available)
            self.assertIn("不在 SVN 工作副本", skipped.note)


class TortoiseCommitLaunchTests(unittest.TestCase):
    def test_build_command_switches_to_utf16_pathfile_when_command_is_long(self) -> None:
        cmd, pathfile = build_tortoise_commit_command(
            [r"E:\svn\503094\SE\attack_001.png", r"E:\svn\503094\SE\attack_001.png", r"E:\svn\503094\SE\attack_002.png"],
            tortoise_path="TortoiseProc.exe",
        )
        self.assertIsNone(pathfile)
        self.assertEqual(cmd[0], "TortoiseProc.exe")
        self.assertEqual(cmd[1], "/command:commit")
        self.assertTrue(cmd[2].startswith("/path:"))
        self.assertEqual(cmd[2].count("*"), 1)
        self.assertNotIn("/closeonend", " ".join(cmd))

        with tempfile.TemporaryDirectory() as tmp:
            long_paths = [str(Path(tmp) / f"角色_第{i}帧_超长命名测试资源.png") for i in range(10)]
            long_cmd, long_pathfile = build_tortoise_commit_command(
                long_paths,
                tortoise_path="TortoiseProc.exe",
                pathfile_dir=tmp,
                max_inline_chars=60,
            )
            self.assertIsNotNone(long_pathfile)
            assert long_pathfile is not None
            self.assertEqual(long_cmd[0:2], ["TortoiseProc.exe", "/command:commit"])
            self.assertEqual(long_cmd[2], f"/pathfile:{long_pathfile}")
            self.assertEqual(long_cmd[3], "/deletepathfile")
            raw = Path(long_pathfile).read_bytes()
            self.assertFalse(raw.startswith((b"\xff\xfe", b"\xfe\xff")))
            decoded = raw.decode("utf-16-le").splitlines()
            self.assertEqual(len(decoded), 10)
            self.assertFalse(decoded[0].startswith("\ufeff"))
            self.assertTrue(os.path.isabs(decoded[0]))

    def test_format_command_line_quotes_paths_after_colon_for_tortoise(self) -> None:
        inline_line = format_tortoise_command_line(
            [
                r"C:\Program Files\TortoiseSVN\bin\TortoiseProc.exe",
                "/command:commit",
                r"/path:E:\my folder\a.png*E:\my folder\b.png",
            ]
        )
        self.assertEqual(
            inline_line,
            r'"C:\Program Files\TortoiseSVN\bin\TortoiseProc.exe" /command:commit /path:"E:\my folder\a.png*E:\my folder\b.png"',
        )
        self.assertNotIn('"/path:', inline_line)

        pathfile_line = format_tortoise_command_line(
            [
                r"C:\Program Files\TortoiseSVN\bin\TortoiseProc.exe",
                "/command:commit",
                r"/pathfile:C:\my temp\list.txt",
                "/deletepathfile",
            ]
        )
        self.assertEqual(
            pathfile_line,
            r'"C:\Program Files\TortoiseSVN\bin\TortoiseProc.exe" /command:commit /pathfile:"C:\my temp\list.txt" /deletepathfile',
        )
        self.assertNotIn('"/pathfile:', pathfile_line)

    def test_launch_handles_spawn_and_missing_tortoise_fallback(self) -> None:
        empty_res = launch_tortoise_commit([])
        self.assertEqual(empty_res.file_count, 0)
        self.assertFalse(empty_res.launched)
        self.assertFalse(empty_res.fallback_copied)

        spawned: list[str | list[str]] = []
        ok_res = launch_tortoise_commit(
            [r"E:\svn\a.png", r"E:\svn\b.png"],
            tortoise_path=r"C:\Program Files\TortoiseSVN\bin\TortoiseProc.exe",
            spawner=lambda cmd: spawned.append(cmd),
        )
        self.assertEqual(ok_res.file_count, 2)
        self.assertTrue(ok_res.launched)
        self.assertFalse(ok_res.fallback_copied)
        self.assertEqual(len(spawned), 1)
        if os.name == "nt":
            self.assertIsInstance(spawned[0], str)
            self.assertIn("/command:commit", spawned[0])
            self.assertIn('/path:"', spawned[0])
            self.assertNotIn("/closeonend", spawned[0])
        else:
            self.assertIsInstance(spawned[0], list)
            self.assertEqual(spawned[0][1], "/command:commit")

        with patch("utils.svn_status.find_tortoise_proc", return_value=None):
            fallback_res = launch_tortoise_commit([r"E:\svn\a.png"])
        self.assertFalse(fallback_res.launched)
        self.assertTrue(fallback_res.fallback_copied)
        self.assertEqual(fallback_res.file_count, 1)


if __name__ == "__main__":
    unittest.main()
