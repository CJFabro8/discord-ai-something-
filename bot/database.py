"""SQLite persistence layer.

Design notes
------------
* The database lives on disk at ``DATABASE_PATH`` (default ``/data/seris.db``).
  Nothing is kept only in memory.
* All access goes through ONE connection owned by ONE worker thread. That
  serialises writes inside the bot (no "database is locked" races between our
  own coroutines) and keeps blocking disk I/O off Discord's event loop.
* WAL journal mode plus ``busy_timeout`` lets outside tools (backup script,
  host file manager copies) read the file while the bot runs.
* Every multi-statement change runs inside an explicit transaction.
* Schema is created/migrated automatically on startup using ``PRAGMA user_version``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar

log = logging.getLogger(__name__)
T = TypeVar("T")

SCHEMA_VERSION = 4

_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    user_id        INTEGER PRIMARY KEY,
    display_name   TEXT NOT NULL,
    first_seen     REAL NOT NULL,
    last_seen      REAL NOT NULL,
    message_count  INTEGER NOT NULL DEFAULT 0,
    messages_since_extract INTEGER NOT NULL DEFAULT 0,
    relationship   TEXT NOT NULL DEFAULT ''
);

-- Short-term conversation log (recent context). Only messages addressed to
-- Seris and Seris's own replies are stored, never the whole channel.
CREATE TABLE IF NOT EXISTS messages (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    scope       TEXT NOT NULL,              -- "c:<channel_id>" or "dm:<user_id>"
    guild_id    INTEGER,
    channel_id  INTEGER,
    user_id     INTEGER,                    -- author (NULL for Seris)
    role        TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    author_name TEXT NOT NULL,
    content     TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT 'text' CHECK (source IN ('text', 'voice')),
    created_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_scope_id ON messages(scope, id);
CREATE INDEX IF NOT EXISTS idx_messages_user ON messages(user_id, id);

-- Where /reset was last used per scope; history before this id is ignored.
CREATE TABLE IF NOT EXISTS scope_state (
    scope            TEXT PRIMARY KEY,
    reset_after_id   INTEGER NOT NULL DEFAULT 0,
    updated_at       REAL NOT NULL
);

-- Long-term memories, one profile per user.
CREATE TABLE IF NOT EXISTS memories (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id        INTEGER NOT NULL,
    kind           TEXT NOT NULL,           -- preference, personal, topic, relationship, event, note
    content        TEXT NOT NULL,
    importance     INTEGER NOT NULL DEFAULT 3 CHECK (importance BETWEEN 1 AND 5),
    private        INTEGER NOT NULL DEFAULT 0, -- 1 = learned in DMs, never surfaced in servers
    created_at     REAL NOT NULL,
    updated_at     REAL NOT NULL,
    last_accessed  REAL,
    access_count   INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_memories_user ON memories(user_id, importance DESC, updated_at DESC);

-- Full-text index over memory content for relevance search (no embeddings
-- needed, so no heavy ML dependencies and almost no RAM).
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    content, content='memories', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content);
END;
CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF content ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, content) VALUES ('delete', old.id, old.content);
    INSERT INTO memories_fts(rowid, content) VALUES (new.id, new.content);
END;

-- Per-server settings (personality, voice).
CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id     INTEGER PRIMARY KEY,
    personality  TEXT,
    voice_id     TEXT,
    autospeak    INTEGER NOT NULL DEFAULT 1,
    updated_at   REAL NOT NULL
);
"""


_SCHEMA_V3 = """
-- Messages seen in servers where observation is switched on (/observe on).
-- Short-lived: pruned after OBSERVE_RETENTION_DAYS; deleted Discord messages are removed.
CREATE TABLE IF NOT EXISTS observed_messages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id   INTEGER NOT NULL UNIQUE,
    guild_id     INTEGER NOT NULL,
    guild_name   TEXT NOT NULL,
    channel_id   INTEGER NOT NULL,
    channel_name TEXT NOT NULL,
    user_id      INTEGER NOT NULL,
    author_name  TEXT NOT NULL,
    content      TEXT NOT NULL,
    created_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_observed_guild ON observed_messages(guild_id, id);
CREATE INDEX IF NOT EXISTS idx_observed_channel ON observed_messages(channel_id, id);
CREATE INDEX IF NOT EXISTS idx_observed_user ON observed_messages(user_id);
CREATE INDEX IF NOT EXISTS idx_observed_time ON observed_messages(created_at);
CREATE VIRTUAL TABLE IF NOT EXISTS observed_fts USING fts5(
    content, content='observed_messages', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS observed_ai AFTER INSERT ON observed_messages BEGIN
    INSERT INTO observed_fts(rowid, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER IF NOT EXISTS observed_ad AFTER DELETE ON observed_messages BEGIN
    INSERT INTO observed_fts(observed_fts, rowid, content) VALUES ('delete', old.id, old.content);
END;

-- Long-term summaries of what happened in each server (events, drama, running jokes).
CREATE TABLE IF NOT EXISTS server_digests (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id     INTEGER NOT NULL,
    guild_name   TEXT NOT NULL,
    summary      TEXT NOT NULL,
    drama        INTEGER NOT NULL DEFAULT 0,
    period_start REAL NOT NULL,
    period_end   REAL NOT NULL,
    created_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_digests_guild ON server_digests(guild_id, period_end DESC);
CREATE INDEX IF NOT EXISTS idx_digests_time ON server_digests(period_end DESC);
CREATE VIRTUAL TABLE IF NOT EXISTS digests_fts USING fts5(
    summary, content='server_digests', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS digests_ai AFTER INSERT ON server_digests BEGIN
    INSERT INTO digests_fts(rowid, summary) VALUES (new.id, new.summary);
END;
CREATE TRIGGER IF NOT EXISTS digests_ad AFTER DELETE ON server_digests BEGIN
    INSERT INTO digests_fts(digests_fts, rowid, summary) VALUES ('delete', old.id, old.summary);
END;
"""


class StorageError(RuntimeError):
    """The persistent storage location is missing or unusable."""


def check_storage(db_path: Path) -> None:
    """Make sure the database directory exists and is writable.

    We deliberately do NOT fall back to a temporary directory: losing memories
    silently is worse than refusing to start.
    """
    directory = db_path.parent
    if not directory.exists():
        raise StorageError(
            f"Persistent storage directory '{directory}' does not exist.\n"
            f"  The database is configured at '{db_path}'.\n"
            "  Fix: create/attach a persistent volume mounted at that directory in your hosting panel,\n"
            "  or set DATABASE_PATH to a folder your host guarantees is persistent. See README.md -> 'Persistent storage'."
        )
    if not directory.is_dir():
        raise StorageError(f"'{directory}' exists but is not a directory (needed for DATABASE_PATH={db_path}).")
    probe = directory / f".seris-write-test-{uuid.uuid4().hex}"
    try:
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
            fh.flush()
            os.fsync(fh.fileno())
    except OSError as exc:
        raise StorageError(
            f"Persistent storage directory '{directory}' is not writable: {exc.strerror or exc}.\n"
            "  Fix: give the bot write permission to that folder, or point DATABASE_PATH somewhere writable and persistent."
        ) from exc
    finally:
        try:
            probe.unlink()
        except OSError:
            pass
    if db_path.exists() and not os.access(db_path, os.R_OK | os.W_OK):
        raise StorageError(f"Database file '{db_path}' exists but is not readable/writable by the bot.")


def integrity_ok(path: Path) -> tuple[bool, str]:
    """Run SQLite's integrity check on a database file."""
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        try:
            row = conn.execute("PRAGMA integrity_check").fetchone()
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        return False, str(exc)
    result = row[0] if row else "no result"
    return result == "ok", result


def apply_pending_restore(db_path: Path) -> str | None:
    """Restore from ``<db dir>/restore/<db name>`` if such a file was uploaded.

    This lets you restore a backup using only a hosting panel's file manager:
    upload the backup as ``/data/restore/seris.db`` and restart the bot.
    The current database is kept as ``seris.db.pre-restore-<timestamp>``.
    Returns a human-readable message if a restore happened.
    """
    candidate = db_path.parent / "restore" / db_path.name
    if not candidate.exists():
        return None
    ok, detail = integrity_ok(candidate)
    if not ok:
        failed = candidate.with_name(candidate.name + f".rejected-{int(time.time())}")
        candidate.rename(failed)
        raise StorageError(f"Restore file '{candidate}' failed the integrity check ({detail}); renamed to '{failed.name}'.")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if db_path.exists():
        keep = db_path.with_name(f"{db_path.name}.pre-restore-{stamp}")
        shutil.copy2(db_path, keep)
    for suffix in ("-wal", "-shm"):
        side = db_path.with_name(db_path.name + suffix)
        if side.exists():
            side.unlink()
    shutil.copy2(candidate, db_path)
    candidate.unlink()
    return f"Restored database from uploaded file (previous database kept as {db_path.name}.pre-restore-{stamp})."


class Database:
    """Async facade over a single SQLite connection running on a worker thread."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sqlite")
        self._conn: sqlite3.Connection | None = None

    # -- lifecycle -----------------------------------------------------------------
    async def open(self) -> None:
        await self._submit(self._open_sync)

    def _open_sync(self) -> None:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        # Keep SQLite's page cache small for low-RAM hosts (~2 MB).
        conn.execute("PRAGMA cache_size=-2000")
        conn.execute("PRAGMA temp_store=FILE")
        self._conn = conn
        self._migrate_sync()
        result = conn.execute("PRAGMA quick_check").fetchone()
        if not result or result[0] != "ok":
            log.error(
                "DATABASE INTEGRITY PROBLEM: %s. The bot will keep running, but restore a backup soon "
                "(see README -> Back up and restore).", result[0] if result else "no result"
            )

    def _migrate_sync(self) -> None:
        conn = self._require()
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise StorageError(
                f"Database schema version {version} is newer than this bot supports ({SCHEMA_VERSION}). "
                "Update the bot code instead of downgrading."
            )
        if version < 1:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for statement in _split_sql(_SCHEMA_V1):
                    conn.execute(statement)
                now = str(time.time())
                conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('created_at', ?)", (now,))
                conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('instance_id', ?)", (uuid.uuid4().hex[:12],))
                conn.execute("PRAGMA user_version=1")
                conn.execute("COMMIT")
                log.info("Created database schema v1 at %s", self.path)
            except Exception:
                conn.execute("ROLLBACK")
                raise
        if version < 2:
            # v2: small key/value table for persistent switches (maintenance, husband mode).
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS flags (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL)"
                )
                conn.execute("PRAGMA user_version=2")
                conn.execute("COMMIT")
                log.info("Migrated database schema to v2")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        if version < 3:
            # v3: server observation (what happens in servers) + long-term server digests.
            conn.execute("BEGIN IMMEDIATE")
            try:
                for statement in _split_sql(_SCHEMA_V3):
                    conn.execute(statement)
                conn.execute("PRAGMA user_version=3")
                conn.execute("COMMIT")
                log.info("Migrated database schema to v3")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        if version < 4:
            # v4: narrated story mode. Archive of finished stories, and a one-time wipe of the old
            # "Hangout" chat data (its messages and scene settings), which this replaces.
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS stories (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id INTEGER NOT NULL,
                        title TEXT NOT NULL,
                        scenario TEXT NOT NULL DEFAULT '',
                        summary TEXT NOT NULL,
                        transcript TEXT NOT NULL,
                        memory_id INTEGER,
                        created_at REAL NOT NULL
                    )"""
                )
                conn.execute("CREATE INDEX IF NOT EXISTS idx_stories_user ON stories(user_id, id DESC)")
                wiped = conn.execute("DELETE FROM messages WHERE scope LIKE 'site:%'").rowcount
                conn.execute("DELETE FROM flags WHERE key LIKE 'hangout:%'")
                conn.execute("DELETE FROM scope_state WHERE scope LIKE 'site:%'")
                conn.execute("PRAGMA user_version=4")
                conn.execute("COMMIT")
                log.info("Migrated database schema to v4 (wiped %d old hangout messages)", wiped)
            except Exception:
                conn.execute("ROLLBACK")
                raise
        # Future migrations: `if version < 5: ...`

    async def close(self) -> None:
        if self._conn is None:
            self._executor.shutdown(wait=True)
            return

        def _close() -> None:
            assert self._conn is not None
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self._conn.execute("PRAGMA optimize")
            except sqlite3.Error:
                pass
            self._conn.close()
            self._conn = None

        await self._submit(_close)
        self._executor.shutdown(wait=True)

    # -- primitives ----------------------------------------------------------------
    def _require(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not open")
        return self._conn

    async def _submit(self, fn: Callable[..., T], *args: Any) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, fn, *args)

    async def run(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run ``fn(conn)`` inside a write transaction (BEGIN IMMEDIATE ... COMMIT)."""

        def _tx() -> T:
            conn = self._require()
            for attempt in range(5):
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as exc:
                    if "locked" not in str(exc).lower() or attempt == 4:
                        raise
                    time.sleep(0.2 * (attempt + 1))
            try:
                result = fn(conn)
                conn.execute("COMMIT")
                return result
            except BaseException:
                conn.execute("ROLLBACK")
                raise

        return await self._submit(_tx)

    async def read(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run a read-only function against the connection (no transaction needed)."""
        return await self._submit(lambda: fn(self._require()))

    async def fetchall(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return await self.read(lambda c: c.execute(sql, tuple(params)).fetchall())

    async def fetchone(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        return await self.read(lambda c: c.execute(sql, tuple(params)).fetchone())

    async def execute(self, sql: str, params: Iterable[Any] = ()) -> int:
        """Execute one write statement in a transaction; returns rowcount (or lastrowid for INSERT)."""

        def _do(c: sqlite3.Connection) -> int:
            cur = c.execute(sql, tuple(params))
            return cur.lastrowid if sql.lstrip().upper().startswith("INSERT") else cur.rowcount

        return await self.run(_do)

    # -- maintenance ---------------------------------------------------------------
    async def backup_to(self, target: Path) -> Path:
        """Write a consistent snapshot using SQLite's online backup API."""
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".partial")

        def _backup() -> None:
            conn = self._require()
            dest = sqlite3.connect(tmp)
            try:
                conn.backup(dest)
            finally:
                dest.close()
            os.replace(tmp, target)

        await self._submit(_backup)
        return target

    async def meta(self) -> dict[str, str]:
        rows = await self.fetchall("SELECT key, value FROM meta")
        return {r["key"]: r["value"] for r in rows}

    def file_size(self) -> int:
        total = 0
        for suffix in ("", "-wal"):
            p = self.path.with_name(self.path.name + suffix)
            if p.exists():
                total += p.stat().st_size
        return total


def _split_sql(script: str) -> list[str]:
    """Split a schema script into statements, keeping trigger bodies intact."""
    statements: list[str] = []
    buf: list[str] = []
    in_trigger = False
    for line in script.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buf.append(line)
        upper = stripped.upper()
        if upper.startswith("CREATE TRIGGER"):
            in_trigger = True
        if in_trigger:
            if upper == "END;":
                statements.append("\n".join(buf))
                buf, in_trigger = [], False
        elif stripped.endswith(";"):
            statements.append("\n".join(buf))
            buf = []
    if buf:
        statements.append("\n".join(buf))
    return statements


async def rotate_backups(db: Database, backup_dir: Path, keep: int) -> Path | None:
    """Create a timestamped snapshot in ``backup_dir`` and delete the oldest beyond ``keep``."""
    if keep <= 0:
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = backup_dir / f"seris-{stamp}.db"
    await db.backup_to(target)
    snapshots = sorted(backup_dir.glob("seris-*.db"))
    for old in snapshots[:-keep]:
        try:
            old.unlink()
        except OSError:
            log.warning("Could not delete old backup %s", old.name)
    return target
