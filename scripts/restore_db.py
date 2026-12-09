"""Restore the Seris database from a backup file.

STOP THE BOT FIRST, then run (from the project folder):
    python scripts/restore_db.py /data/backups/seris-20260101-120000.db

The current database is kept as seris.db.pre-restore-<timestamp>.

No console? Upload the backup through the file manager as /data/restore/seris.db
and restart the bot instead; it restores automatically on startup.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 1
    source = Path(sys.argv[1])
    db_path = Path(os.environ.get("DATABASE_PATH", "/data/seris.db"))
    if not source.exists():
        print(f"Backup file not found: {source}")
        return 1
    conn = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    except sqlite3.DatabaseError as exc:
        print(f"Not a valid SQLite database: {exc}")
        return 2
    finally:
        conn.close()
    if result != "ok" or "memories" not in tables:
        print(f"Refusing to restore: integrity={result}, tables={sorted(tables)}")
        return 2
    if db_path.exists():
        keep = db_path.with_name(f"{db_path.name}.pre-restore-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(db_path, keep)
        print(f"Current database saved as {keep}")
    for suffix in ("-wal", "-shm"):
        side = db_path.with_name(db_path.name + suffix)
        if side.exists():
            side.unlink()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, db_path)
    print(f"Restored {source} -> {db_path}. Start the bot again.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
