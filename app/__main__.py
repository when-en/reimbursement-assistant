import argparse
import ctypes
import os
from pathlib import Path
import sys

from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from app import __version__
from app.main_window import MainWindow
from core.models import AppError, StorageError
from database.connection import Database
from database.repository import Repository


def local_data_directory(override: Path | None) -> Path:
    if override is None:
        app_data = os.environ.get("LOCALAPPDATA")
        override = (Path(app_data) if app_data else Path.home() / "AppData" / "Local") / "报销助手"
    try:
        resolved = override.expanduser().resolve()
    except (OSError, RuntimeError):
        raise StorageError("无法确定本机数据目录。") from None
    if os.name == "nt":
        get_drive_type = ctypes.windll.kernel32.GetDriveTypeW
        get_drive_type.argtypes = (ctypes.c_wchar_p,)
        if resolved.drive.startswith("\\\\") or get_drive_type(resolved.anchor) == 4:
            raise StorageError("请选择本机数据目录。SQLite 数据库需保存在本机磁盘。")
    return resolved


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="启动报销助手桌面版")
    parser.add_argument("--data-dir", type=Path, help="指定独立的本机数据目录，适用于测试或调试")
    parser.add_argument("--version", action="version", version=__version__)
    args = parser.parse_args(argv)

    if os.name == "nt":
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("ReimbursementAssistant.App")
    application = QApplication([sys.argv[0]])
    application.setApplicationName("报销助手")
    application.setApplicationVersion(__version__)
    application.setWindowIcon(QIcon(str(Path(__file__).resolve().parents[1] / "assets" / "reimbursement.ico")))
    application.setStyle("Fusion")
    if os.name == "nt":
        application.setFont(QFont("Microsoft YaHei UI", 10))
    try:
        database = Database(local_data_directory(args.data_dir) / "reimbursements.sqlite3")
        database.initialize()
    except AppError as error:
        QMessageBox.critical(None, "无法启动报销助手", str(error))
        return 1
    window = MainWindow(Repository(database))
    window.show()
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())
