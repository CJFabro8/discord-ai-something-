"""Server awareness: recording, deletion, digests, and where gossip is allowed."""

import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from bot.ai import LiteRouterClient
from bot.config import load_settings
from bot.database import Database
from bot.memory import MemoryStore
from bot.observer import Observer, ObserverStore
from tests.test_ai import _ok, provider  # noqa: F401  (reuse fake LiteRouter server fixture)

GOSSIP_GUILD = 500
OTHER_GUILD = 600
GOSSIP_USER = 889978165055873134


def fake_message(mid, guild_id, guild_name, channel_id, author, content, bot=False, nsfw=False):
    return SimpleNamespace(
        id=mid,
        guild=SimpleNamespace(id=guild_id, name=guild_name),
        channel=SimpleNamespace(id=channel_id, name="general", is_nsfw=lambda: nsfw),
        author=SimpleNamespace(id=hash(author) % 10**6, name=author, display_name=author, bot=bot),
        webhook_id=None,
        content=content,
        created_at=datetime.now(timezone.utc),
    )


@pytest.fixture
async def setup(provider, env):  # noqa: F811
    env.setenv("GOSSIP_GUILD_IDS", str(GOSSIP_GUILD))
    env.setenv("DIGEST_MIN_MESSAGES", "5")
    cfg = load_settings(load_dotenv_file=False)
    db = Database(cfg.database_path)
    await db.open()
    client = LiteRouterClient(cfg)
    store = ObserverStore(db)
    obs = Observer(cfg, store, client, MemoryStore(db).get_flag)
    yield obs, store, provider
    await client.close()
    await db.close()


async def test_gossip_policy(setup):
    obs, _, _ = setup
    assert obs.gossip_allowed(GOSSIP_GUILD, 1)
    assert not obs.gossip_allowed(OTHER_GUILD, GOSSIP_USER)  # not in other servers, even for that user
    assert obs.gossip_allowed(None, GOSSIP_USER)  # DMs with the gossip user
    assert not obs.gossip_allowed(None, 1)


async def test_record_skip_and_delete(setup):
    obs, store, _ = setup
    assert not obs.should_record(fake_message(1, OTHER_GUILD, "Other", 10, "botty", "x", bot=True))
    assert not obs.should_record(fake_message(1, OTHER_GUILD, "Other", 10, "a", "x", nsfw=True))
    m = fake_message(1, OTHER_GUILD, "Other", 10, "lexy", "why are you here")
    assert obs.should_record(m)
    await store.record(m, m.content)
    await store.record(m, m.content)  # duplicate ignored
    assert (await store.stats())["observed"] == 1
    await store.delete_messages([1])
    assert (await store.stats())["observed"] == 0


async def test_context_outside_gossip_server_is_local_only(setup):
    obs, store, _ = setup
    await store.record(fake_message(1, OTHER_GUILD, "Other", 10, "lexy", "lexy and sukuna are fighting again"), "lexy and sukuna are fighting again")
    await store.record(fake_message(2, 700, "Third", 20, "boe", "secret third server drama"), "secret third server drama")
    ctx, gossip = await obs.context_for(guild_id=OTHER_GUILD, channel_id=10, user_id=GOSSIP_USER, query="drama", exclude_message_id=None)
    assert not gossip
    assert "fighting" in ctx and "third server" not in ctx
    ctx, gossip = await obs.context_for(guild_id=GOSSIP_GUILD, channel_id=99, user_id=1, query="drama fighting", exclude_message_id=None)
    assert gossip and "third server drama" in ctx and "Third" in ctx


async def test_digests_and_prune(setup):
    obs, store, fake = setup
    for i in range(6):
        await store.record(fake_message(100 + i, OTHER_GUILD, "Other", 10, "lexy", f"argument message {i}"), f"argument message {i}")
    fake.responses.append((200, _ok(json.dumps({"summary": "Lexy and Sukuna argued about who belongs here.", "drama": True})), {}))
    assert await obs.run_digests() == 1
    assert await obs.run_digests() == 0  # nothing new since last digest
    ctx, _ = await obs.context_for(guild_id=GOSSIP_GUILD, channel_id=1, user_id=1, query="who argued", exclude_message_id=None)
    assert "Lexy and Sukuna argued" in ctx and "(drama)" in ctx
    # Old raw messages expire; digests are kept longer.
    await store.db.execute("UPDATE observed_messages SET created_at=?", (time.time() - 30 * 86400,))
    removed, kept = await store.prune(14, 180)
    assert removed == 6 and kept == 0
    assert (await store.stats())["digests"] == 1
