from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from PySide6.QtCore import QSettings

from models.sync_options import SYNC_MODE_AUTO, SYNC_MODE_UI
from utils.app_settings import AppSettings
from utils.workspace_presets import (
    WorkspacePreset,
    default_preset_name,
    load_workspace_presets,
    remove_workspace_preset,
    serialize_workspace_presets,
    upsert_workspace_preset,
)


class WorkspacePresetTests(unittest.TestCase):
    def test_load_and_serialize_handle_invalid_inputs_safely(self) -> None:
        self.assertEqual(load_workspace_presets(None), [])
        self.assertEqual(load_workspace_presets(""), [])
        self.assertEqual(load_workspace_presets("not-json"), [])

        presets = [
            WorkspacePreset("战斗角色", r"D:\Art\Hero", r"E:\SVN\Hero", SYNC_MODE_AUTO),
            WorkspacePreset("UI版署", r"D:\UI\New", r"E:\SVN\UI", SYNC_MODE_UI),
        ]
        raw = serialize_workspace_presets(presets)
        restored = load_workspace_presets(raw)
        self.assertEqual(
            restored,
            [
                WorkspacePreset("战斗角色", "D:/Art/Hero", "E:/SVN/Hero", SYNC_MODE_AUTO),
                WorkspacePreset("UI版署", "D:/UI/New", "E:/SVN/UI", SYNC_MODE_UI),
            ],
        )

    def test_upsert_and_remove_dedupe_case_insensitively(self) -> None:
        first = WorkspacePreset("Hero", "D:/src1", "E:/dst1", SYNC_MODE_AUTO)
        updated_same = WorkspacePreset("hero", "D:/src2", "E:/dst2", SYNC_MODE_UI)
        items = upsert_workspace_preset([first], updated_same)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].source_path, "D:/src2")
        self.assertEqual(items[0].mode, SYNC_MODE_UI)

        after_remove, changed = remove_workspace_preset(items, "HERO")
        self.assertTrue(changed)
        self.assertEqual(after_remove, [])

        still_empty, not_changed = remove_workspace_preset(after_remove, "missing")
        self.assertFalse(not_changed)
        self.assertEqual(still_empty, [])

    def test_default_preset_name_formatting(self) -> None:
        self.assertEqual(default_preset_name("D:/Art/503094", "E:/SVN/503094", SYNC_MODE_AUTO), "503094")
        self.assertEqual(default_preset_name("D:/Art/New", "E:/SVN/UI", SYNC_MODE_UI), "[UI] New → UI")

    def test_app_settings_persists_workspace_presets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ini = Path(tmp) / "settings.ini"
            qs = QSettings(str(ini), QSettings.IniFormat)
            settings = AppSettings(qs)
            self.assertEqual(settings.workspace_presets(), [])

            preset = WorkspacePreset("UI图标", "D:/UI/Icons", "E:/SVN/UI", SYNC_MODE_UI)
            settings.save_workspace_presets([preset])

            reloaded = AppSettings(QSettings(str(ini), QSettings.IniFormat)).workspace_presets()
            self.assertEqual(reloaded, [preset])


if __name__ == "__main__":
    unittest.main()
