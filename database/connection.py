from collections.abc import Iterator
from contextlib import closing, contextmanager
import sqlite3
from pathlib import Path

from core.models import StorageError
from database.migration_backup import save_migration_backup
from database.migrations import MIGRATIONS


class Database:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(self.path, timeout=5)) as connection:
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA foreign_keys = ON")
                with connection:
                    connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    yield connection
        except sqlite3.Error as exc:
            error_name = getattr(exc, "sqlite_errorname", "")
            locked_message = ("database is locked", "database table is locked", "database schema is locked")
            if error_name.startswith(("SQLITE_BUSY", "SQLITE_LOCKED")) or (
                isinstance(exc, sqlite3.OperationalError) and str(exc).startswith(locked_message)
            ):
                raise StorageError("本机数据库正忙，请稍后重试。") from None
            raise StorageError("无法读写本机数据库。请检查数据目录的权限、空间和数据库状态。") from None

    def initialize(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise StorageError("无法创建本机数据目录，请检查目录权限。") from None
        with self.transaction(write=True) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise StorageError("数据库由较新版本创建，请用相应或更新的报销助手打开。")
            if version < len(MIGRATIONS) and (
                version or connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'").fetchone()
            ):
                try:
                    save_migration_backup(self.path, version, len(MIGRATIONS))
                except (OSError, sqlite3.Error):
                    raise StorageError("升级前的数据库备份未通过验证，升级已停止。") from None
            for next_version, migration in enumerate(MIGRATIONS[version:], version + 1):
                migration(connection)
                connection.execute(f"PRAGMA user_version = {next_version}")
