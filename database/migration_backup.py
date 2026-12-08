from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
from uuid import uuid4


def save_migration_backup(path: Path, previous: int, target: int) -> Path:
    """Copy committed state while the caller holds a write reservation."""
    directory = path.parent / "migration-backups"
    directory.mkdir(exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = directory / f"pre-v{previous}-to-v{target}-{timestamp}-{uuid4().hex}.sqlite3"
    staging = backup.with_suffix(".part")
    try:
        with closing(sqlite3.connect(path, timeout=5)) as source:
            with closing(sqlite3.connect(staging, timeout=5)) as destination:
                source.backup(destination)
                intact = destination.execute("PRAGMA quick_check").fetchall() == [("ok",)]
                if not intact or destination.execute("PRAGMA foreign_key_check").fetchone():
                    raise sqlite3.DatabaseError("Migration backup integrity check failed")
                if destination.execute("PRAGMA user_version").fetchone()[0] != previous:
                    raise sqlite3.DatabaseError("Unexpected schema version in migration backup")
        with staging.open("rb+") as stream:
            os.fsync(stream.fileno())
        os.replace(staging, backup)
    finally:
        staging.unlink(missing_ok=True)
    return backup
