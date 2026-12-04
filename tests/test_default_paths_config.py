"""外部默认路径配置（default_paths.json）的纯 Python 单元测试。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from utils.default_paths_config import (
    load_external_defaults,
    platform_default_backup_dir,
    resolve_default_backup_dir,
    resolve_default_pinned_targets,
)


class DefaultPathsConfigTests(unittest.TestCase):
    def test_missing_or_corrupt_json_falls_back_to_clean_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.json"
            ext_missing = load_external_defaults(missing)
            self.assertEqual(ext_missing.backup_dir, "")
            self.assertEqual(ext_missing.pinned_targets, ())

            corrupt = Path(tmp) / "corrupt.json"
            corrupt.write_text("{not valid json", encoding="utf-8")
            ext_corrupt = load_external_defaults(corrupt)
            self.assertEqual(ext_corrupt.backup_dir, "")
            self.assertEqual(ext_corrupt.pinned_targets, ())

            wrong_type = Path(tmp) / "list.json"
            wrong_type.write_text('["a", "b"]', encoding="utf-8")
            self.assertEqual(load_external_defaults(wrong_type).backup_dir, "")

            resolved_backup = resolve_default_backup_dir(missing)
            self.assertEqual(resolved_backup, platform_default_backup_dir())
            self.assertNotIn("MiaoSpritesPackage", resolved_backup)

            resolved_pinned = resolve_default_pinned_targets(missing)
            self.assertEqual(resolved_pinned, [])

    def test_valid_external_json_overrides_defaults_and_filters_invalid_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "default_paths.json"
            backup_path = root / "team_backups"
            pinned_a = root / "Roles"
            pinned_b = root / "UI"
            cfg.write_text(
                json.dumps(
                    {
                        "backup_dir": str(backup_path),
                        "pinned_targets": [str(pinned_a), str(pinned_a).lower(), "  ", str(pinned_b), 123],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            ext = load_external_defaults(cfg)
            self.assertEqual(ext.backup_dir, str(backup_path).replace("\\", "/"))
            self.assertEqual(resolve_default_backup_dir(cfg), ext.backup_dir)
            self.assertEqual(
                resolve_default_pinned_targets(cfg),
                [str(pinned_a).replace("\\", "/"), str(pinned_b).replace("\\", "/")],
            )

            # 相对路径的 backup_dir 会被安全忽略并回落系统默认目录
            rel_cfg = root / "relative_backup.json"
            rel_cfg.write_text(json.dumps({"backup_dir": "relative/backups"}), encoding="utf-8")
            self.assertEqual(load_external_defaults(rel_cfg).backup_dir, "")
            self.assertEqual(resolve_default_backup_dir(rel_cfg), platform_default_backup_dir())

    def test_candidate_config_auto_discovery_works_for_source_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_cfg = Path(tmp) / "default_paths.json"
            target_backup = str((Path(tmp) / "ext_backup")).replace("\\", "/")
            fake_cfg.write_text(json.dumps({"backup_dir": target_backup}), encoding="utf-8")
            with patch("utils.default_paths_config.candidate_config_paths", return_value=[fake_cfg]):
                self.assertEqual(resolve_default_backup_dir(), target_backup)
            with patch("utils.default_paths_config.os.name", "posix"):
                self.assertTrue(platform_default_backup_dir().endswith("/Documents/MMY-ActionFileSync-Backups"))


if __name__ == "__main__":
    unittest.main()
