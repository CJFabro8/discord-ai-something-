import pytest

from bot.database import Database
from bot.memory import MemoryStore, keywords, scope_for, similarity


@pytest.fixture
async def store(tmp_path):
    db = Database(tmp_path / "seris.db")
    await db.open()
    yield MemoryStore(db, retention_per_scope=60)
    await db.close()


def test_keywords_and_similarity():
    assert "pizza" in keywords("I really love pizza and hiking!")
    assert "really" not in keywords("I really love pizza")
    assert similarity("Alex's favourite colour is blue", "Alex's favourite colour is green") >= 0.6
    assert similarity("Alex has a cat named Miso", "Alex works as a nurse") < 0.3
    assert scope_for(5, 9, False) == "c:5"
    assert scope_for(5, 9, True) == "dm:9"


async def test_dedupe_updates_instead_of_duplicating(store):
    a, created_a = await store.add_memory(1, "preference", "Alex's favourite colour is blue", 3)
    b, created_b = await store.add_memory(1, "preference", "Alex's favourite colour is green", 4)
    assert created_a and not created_b and a == b
    mems = await store.list_memories(1)
    assert len(mems) == 1 and "green" in mems[0].content and mems[0].importance == 4


async def test_retrieval_relevance_and_user_isolation(store):
    await store.add_memory(1, "personal", "Alex has a cat named Miso", 3)
    await store.add_memory(1, "personal", "Alex works night shifts as a nurse", 3)
    await store.add_memory(1, "preference", "Alex loves spicy ramen", 2)
    await store.add_memory(2, "personal", "Sam has a dog named Biscuit", 5)
    got = await store.retrieve(1, "how is your cat doing?", k=2, include_private=False)
    assert got[0].content == "Alex has a cat named Miso"
    assert all(m.user_id == 1 for m in got)


async def test_private_memories_hidden_in_servers(store):
    await store.add_memory(1, "personal", "Alex is nervous about a medical test", 5, private=True)
    assert await store.retrieve(1, "medical test", k=5, include_private=False) == []
    assert len(await store.retrieve(1, "medical test", k=5, include_private=True)) == 1


async def test_core_memories_included_without_keyword_match(store):
    await store.add_memory(1, "personal", "Alex's name is pronounced AL-ex and they use they/them", 5)
    got = await store.retrieve(1, "what's up", k=3, include_private=False)
    assert got and "pronounced" in got[0].content


async def test_history_reset_budget_and_prune(store):
    scope = "c:100"
    for i in range(70):
        await store.add_message(scope=scope, guild_id=1, channel_id=100, user_id=1, role="user", author_name="Alex", content=f"message {i}")
    hist = await store.recent_history(scope, limit=10, char_budget=10000)
    assert [h.content for h in hist][-1] == "message 69" and len(hist) == 10
    small = await store.recent_history(scope, limit=10, char_budget=40)
    assert 1 <= len(small) < 10
    # pruning ran after 50 inserts; retention is 60
    count = await store.db.fetchone("SELECT COUNT(*) FROM messages WHERE scope=?", (scope,))
    assert count[0] <= 60 + 20
    await store.reset_scope(scope)
    assert await store.recent_history(scope, limit=10, char_budget=10000) == []
    await store.add_message(scope=scope, guild_id=1, channel_id=100, user_id=1, role="user", author_name="Alex", content="after reset")
    assert [h.content for h in await store.recent_history(scope, 10, 10000)] == ["after reset"]


async def test_forget_clear_everything_export(store):
    await store.touch_user(1, "Alex")
    m, _ = await store.add_memory(1, "note", "Alex is learning Japanese", 3)
    await store.add_memory(1, "note", "Alex plays bass guitar", 3)
    assert not await store.forget(2, m)  # can't delete someone else's memory
    assert await store.forget(1, m)
    data = await store.export_user(1)
    assert data["user"]["display_name"] == "Alex" and len(data["memories"]) == 1
    await store.add_message(scope="c:1", guild_id=1, channel_id=1, user_id=1, role="user", author_name="Alex", content="hi")
    mems, msgs = await store.forget_everything(1)
    assert (mems, msgs) == (1, 1)
    assert await store.get_user(1) is None


async def test_touch_user_counts(store):
    u = await store.touch_user(1, "Alex")
    u = await store.touch_user(1, "Alex2")
    assert u["message_count"] == 2 and u["messages_since_extract"] == 2 and u["display_name"] == "Alex2"
    await store.mark_extracted(1)
    assert (await store.get_user(1))["messages_since_extract"] == 0


async def test_guild_settings(store):
    assert (await store.guild_settings(5))["autospeak"] == 1
    await store.update_guild_settings(5, personality="noct", voice_id="abc")
    await store.update_guild_settings(5, autospeak=0)
    gs = await store.guild_settings(5)
    assert gs["personality"] == "noct" and gs["voice_id"] == "abc" and gs["autospeak"] == 0
