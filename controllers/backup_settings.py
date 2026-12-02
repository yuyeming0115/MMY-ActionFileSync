"""传输前备份设置管理：从 main_controller.py 拆出来的一块，负责备份配置读写与目录操作。

本模块只响应主线程上的启动恢复和界面点击/输入事件，不接收后台线程信号，
因此按约定作为普通 Python 类实现，不需要继承 QObject。
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QMessageBox

from services.backup_service import default_backup_dir

if TYPE_CHECKING:
    from controllers.main_controller import MainController


class BackupSettings:
    """负责传输前备份开关、备份路径设置、打开和恢复默认目录。"""

    def __init__(self, host: "MainController") -> None:
        self._host = host

    def restore(self) -> None:
        """从设置读取传输前备份配置；首次使用时填默认备份目录，并同步底部状态按钮。"""
        host = self._host
        # 从没设置过备份目录时，用当前系统的默认备份目录
        enabled, backup_dir = host.settings.backup_config(default_dir=default_backup_dir())
        host.source_target_bar.set_backup_config(enabled, backup_dir)
        host.transfer_panel.set_backup_status(enabled, backup_dir)

    def on_changed(self, enabled: bool, backup_dir: str, *, sync_settings: bool = True) -> None:
        """保存备份开关和路径；正在打字时先缓存在内存，失焦后再写盘，并同步底部状态按钮。"""
        # sync_settings=False：用户正在输入框里打字，先记在内存里，打完再写盘
        self._host.settings.save_backup_config(enabled, backup_dir, sync=sync_settings)
        self._host.transfer_panel.set_backup_status(enabled, backup_dir)

    def open_settings_dialog(self) -> None:
        """打开覆盖前备份设置弹窗。"""
        self._host.source_target_bar.open_backup_dialog()

    def open_dir(self, path: str) -> None:
        """在文件管理器中打开备份目录；目录尚未创建时询问是否先创建。"""
        host = self._host
        target = (path or "").strip() or host.source_target_bar.backup_config()[1]
        if not target:
            QMessageBox.information(host.window, "提示", "请先设置备份目录。")
            return
        folder = Path(target)
        if folder.is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
            return
        reply = QMessageBox.question(
            host.window,
            "备份目录尚未创建",
            f"备份目录当前不存在（首次执行有覆盖的传输时会自动创建）：\n{target}\n\n是否现在创建并打开？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply == QMessageBox.Yes:
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                QMessageBox.warning(host.window, "创建备份目录失败", f"无法创建备份目录：\n{target}\n\n{exc}")
                return
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def reset_dir(self) -> None:
        """恢复默认备份目录并刷新设置和日志。"""
        host = self._host
        default_dir = default_backup_dir()
        enabled, _ = host.source_target_bar.backup_config()
        host.source_target_bar.set_backup_config(enabled, default_dir)
        self.on_changed(enabled, default_dir)
        host.transfer_panel.append_log(f"已恢复默认备份目录: {default_dir}", "info")
