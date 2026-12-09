"""Make a consistent backup of the Seris database (safe while the bot is running).

Usage (from the project folder, e.g. in the host's console):
    python scripts/backup_db.py                 # -> /data/backups/seris-<timestamp>.db
    python scripts/backup_db.py /path/out.db
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path


def main() -> int:
    db_path = Path(os.environ.get("DATABASE_PATH", "/data/seris.db"))
    if not db_path.exists():
        print(f"Database not found at {db_path}. Set DATABASE_PATH if it lives elsewhere.")
        return 1
    if len(sys.argv) > 1:
        target = Path(sys.argv[1])
    else:
        target = db_path.parent / "backups" / f"seris-{time.strftime('%Y%m%d-%H%M%S')}.db"
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
        ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        dst.close()
        src.close()
    print(f"Backup written to {target} ({target.stat().st_size} bytes), integrity: {ok}")
    return 0 if ok == "ok" else 2


if __name__ == "__main__":
    sys.exit(main())
