import sqlite3

import pytest

from bot.config import ConfigError, load_settings
from bot.database import Database, StorageError, apply_pending_restore, check_storage, integrity_ok, rotate_backups


def test_missing_required_vars(env):
    env.delenv("DISCORD_TOKEN")
    with pytest.raises(ConfigError, match="DISCORD_TOKEN"):
        load_settings(load_dotenv_file=False)


def test_defaults_and_base_url_normalisation(env):
    env.delenv("DATABASE_PATH")
    env.setenv("LITEROUTER_BASE_URL", "https://api.example.com/v1/chat/completions")
    s = load_settings(load_dotenv_file=False)
    assert str(s.database_path) == "/data/seris.db"
    assert s.literouter_base_url == "https://api.example.com/v1"
    assert s.voice_enabled is False


def test_voice_enabled_when_keys_set(env):
    env.setenv("ELEVENLABS_API_KEY", "el-key-123456")
    env.setenv("ELEVENLABS_VOICE_ID", "voice123")
    assert load_settings(load_dotenv_file=False).voice_enabled


def test_storage_missing_dir_is_clear_error(tmp_path):
    with pytest.raises(StorageError, match="does not exist"):
        check_storage(tmp_path / "nope" / "seris.db")


def test_storage_not_a_directory(tmp_path):
    f = tmp_path / "file"
    f.write_text("x")
    with pytest.raises(StorageError, match="not a directory"):
        check_storage(f / "seris.db")


def test_storage_ok(tmp_path):
    check_storage(tmp_path / "seris.db")
    assert list(tmp_path.iterdir()) == []  # probe file cleaned up


async def test_schema_created_and_persists_across_reopen(tmp_path):
    path = tmp_path / "seris.db"
    db = Database(path)
    await db.open()
    meta1 = await db.meta()
    await db.execute("INSERT INTO users(user_id, display_name, first_seen, last_seen) VALUES (1, 'a', 0, 0)")
    await db.close()

    db2 = Database(path)
    await db2.open()
    meta2 = await db2.meta()
    row = await db2.fetchone("SELECT display_name FROM users WHERE user_id=1")
    version = await db2.fetchone("PRAGMA user_version")
    mode = await db2.fetchone("PRAGMA journal_mode")
    await db2.close()
    assert row["display_name"] == "a"
    assert meta1["created_at"] == meta2["created_at"]
    assert meta1["instance_id"] == meta2["instance_id"]
    assert version[0] == 4
    assert mode[0] == "wal"


async def test_transaction_rolls_back_on_error(tmp_path):
    db = Database(tmp_path / "seris.db")
    await db.open()

    def bad(c):
        c.execute("INSERT INTO users(user_id, display_name, first_seen, last_seen) VALUES (5, 'x', 0, 0)")
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await db.run(bad)
    assert await db.fetchone("SELECT * FROM users WHERE user_id=5") is None
    await db.close()


async def test_backup_rotation_and_restore(tmp_path):
    path = tmp_path / "seris.db"
    db = Database(path)
    await db.open()
    await db.execute("INSERT INTO users(user_id, display_name, first_seen, last_seen) VALUES (7, 'before', 0, 0)")
    backup_dir = tmp_path / "backups"
    import time as _t

    made = []
    for i in range(3):
        made.append(await rotate_backups(db, backup_dir, keep=2))
        _t.sleep(1.05)
    assert len(list(backup_dir.glob("seris-*.db"))) == 2
    assert integrity_ok(made[-1])[0]
    await db.execute("UPDATE users SET display_name='after' WHERE user_id=7")
    await db.close()

    # Restore procedure: upload backup as <dir>/restore/seris.db and restart.
    (tmp_path / "restore").mkdir()
    (tmp_path / "restore" / "seris.db").write_bytes(made[-1].read_bytes())
    msg = apply_pending_restore(path)
    assert msg and "Restored" in msg
    assert not (tmp_path / "restore" / "seris.db").exists()
    assert list(tmp_path.glob("seris.db.pre-restore-*"))
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT display_name FROM users WHERE user_id=7").fetchone()[0] == "before"
    conn.close()


def test_restore_rejects_corrupt_file(tmp_path):
    (tmp_path / "restore").mkdir()
    (tmp_path / "restore" / "seris.db").write_bytes(b"not a database" * 100)
    with pytest.raises(StorageError, match="integrity"):
        apply_pending_restore(tmp_path / "seris.db")
