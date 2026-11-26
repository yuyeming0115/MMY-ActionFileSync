"""程序设置统一入口 AppSettings 的测试：默认值、保存后读回、坏数据兜底，以及「只能从这里读写设置」的检查。"""

from __future__ import annotations

import importlib.util
import re
import tempfile
import unittest
from pathlib import Path

HAS_QT = importlib.util.find_spec("PySide6") is not None

if HAS_QT:
    from PySide6.QtCore import QSettings

    from models.sync_options import SYNC_MODE_AUTO, SYNC_MODE_UI, UI_MATCH_FILENAME, UI_MATCH_RELATIVE, SyncOptions
    from utils.app_settings import KEY_PREVIEW_ZOOM, KEY_SYNC_MODE, AppSettings

PROJECT_ROOT = Path(__file__).resolve().parent.parent


@unittest.skipUnless(HAS_QT, "需要安装 PySide6")
class AppSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        # 每个测试用一个临时 ini 文件，不碰真实设置
        self.temp_dir = tempfile.TemporaryDirectory()
        self.ini = str(Path(self.temp_dir.name) / "settings.ini")
        self.settings = AppSettings(QSettings(self.ini, QSettings.IniFormat))

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def reopen(self) -> AppSettings:
        """写盘后重新打开同一个文件，模拟「关掉程序再打开」。"""
        self.settings.sync()
        return AppSettings(QSettings(self.ini, QSettings.IniFormat))

    def test_defaults_when_nothing_saved(self) -> None:
        s = self.settings
        self.assertEqual(s.preview_zoom(), 100)
        self.assertEqual(s.preview_offset_y(), 50)
        self.assertTrue(s.compass_visible())
        self.assertIsNone(s.window_geometry())
        self.assertEqual(s.last_paths(), ("", ""))
        self.assertEqual(s.recent_paths("source"), [])
        self.assertEqual(s.backup_config(default_dir="D:/备份"), (True, "D:/备份"))
        options = s.sync_options()
        self.assertEqual((options.mode, options.ui_match_strategy), (SYNC_MODE_AUTO, UI_MATCH_RELATIVE))
        self.assertTrue(options.ui_overwrite_only)
        self.assertFalse(options.ui_include_non_images)
        self.assertEqual(s.column_widths("any/columns", 3, [10, 20, 30]), [10, 20, 30])

    def test_values_survive_restart(self) -> None:
        s = self.settings
        s.save_last_paths("D:/src/503094", "E:/svn/503094")
        s.save_sync_options(SyncOptions(mode=SYNC_MODE_UI, ui_match_strategy=UI_MATCH_FILENAME,
                                        ui_overwrite_only=False, ui_include_non_images=True))
        s.save_backup_config(False, "D:\\备份\\zip")
        s.save_column_widths("transferPreview/columnWidths", [200, 500, 150, 80])
        s.save_redundancy_text("directions", "E, N")

        again = self.reopen()
        self.assertEqual(again.last_paths(), ("D:/src/503094", "E:/svn/503094"))
        options = again.sync_options()
        self.assertEqual((options.mode, options.ui_match_strategy), (SYNC_MODE_UI, UI_MATCH_FILENAME))
        self.assertFalse(options.ui_overwrite_only)
        self.assertTrue(options.ui_include_non_images)
        # 备份目录读回来是统一的正斜杠写法
        self.assertEqual(again.backup_config(default_dir="unused"), (False, "D:/备份/zip"))
        self.assertEqual(again.column_widths("transferPreview/columnWidths", 4, [1, 1, 1, 1]), [200, 500, 150, 80])
        self.assertEqual(again.redundancy_text("directions"), "E, N")

    def test_cleared_backup_dir_stays_empty(self) -> None:
        """用户特意清空备份目录后，不能偷偷换回默认目录。"""
        self.settings.save_backup_config(True, "")
        self.assertEqual(self.reopen().backup_config(default_dir="D:/默认"), (True, ""))

    def test_recent_paths_newest_first_no_duplicates_and_single_item(self) -> None:
        s = self.settings
        s.add_recent_path("source", "D:/a")
        # 只有 1 条时，重新打开读回来也必须是列表，而不是被拆成一个个字母
        self.assertEqual(self.reopen().recent_paths("source"), ["D:/a"])
        s.add_recent_path("source", "D:/b")
        s.add_recent_path("source", "D:/a")  # 重复：挪到最前面
        self.assertEqual(s.recent_paths("source"), ["D:/a", "D:/b"])
        for index in range(15):
            s.add_recent_path("source", f"D:/dir{index}")
        self.assertEqual(len(s.recent_paths("source")), 10)
        self.assertEqual(s.recent_paths("source")[0], "D:/dir14")
        s.add_recent_path("source", "")  # 空路径不记
        self.assertEqual(s.recent_paths("source")[0], "D:/dir14")

    def test_broken_values_fall_back_to_defaults(self) -> None:
        """设置文件被改坏时，用默认值，程序不能报错。"""
        qs = self.settings.qsettings
        qs.setValue(KEY_PREVIEW_ZOOM, "abc")
        qs.setValue(KEY_SYNC_MODE, "不认识的模式")
        qs.setValue("transferPreview/columnWidths", ["100", "abc"])
        self.assertEqual(self.settings.preview_zoom(), 100)
        self.assertEqual(self.settings.sync_options().mode, SYNC_MODE_AUTO)
        self.assertEqual(self.settings.column_widths("transferPreview/columnWidths", 2, [7, 8]), [7, 8])


class SettingsAccessRuleTests(unittest.TestCase):
    """规则检查：界面和控制器里不能再直接写 settings.value("键名")，必须通过 AppSettings 的方法。"""

    def test_views_and_controllers_do_not_touch_raw_settings(self) -> None:
        pattern = re.compile(r"settings(\(\))?\.(value|setValue|contains|remove)\(")
        offenders = []
        for folder in ("views", "controllers"):
            for path in sorted((PROJECT_ROOT / folder).glob("*.py")):
                for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                    if pattern.search(line):
                        offenders.append(f"{folder}/{path.name}:{number}: {line.strip()}")
        self.assertFalse(offenders, "请改用 utils/app_settings.py 里的方法:\n" + "\n".join(offenders))


if __name__ == "__main__":
    unittest.main()
