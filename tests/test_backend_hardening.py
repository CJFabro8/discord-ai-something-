"""Backend hardening: task safety, panel lockout, memory cap, provider error bodies, story retry/continue."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.ai import AIError, AIRateLimited, LiteRouterClient, MemoryExtractor
from bot.chat import ConversationService
from bot.config import load_settings
from bot.control import ControlService
from bot.control_panel import create_app
from bot.database import Database
from bot.memory import MemoryStore
from bot.personality import PersonalityManager
from bot.tasks import pending, spawn
from tests.test_ai import _ok, provider  # noqa: F401

ME = 889978165055873134


async def test_spawn_keeps_tasks_and_logs_errors(caplog):
    done = asyncio.Event()

    async def ok():
        done.set()

    async def boom():
        raise RuntimeError("kaboom")

    spawn(ok())
    spawn(boom(), name="boom-task")
    await asyncio.sleep(0.05)
    assert done.is_set() and pending() == 0
    assert "boom-task" in caplog.text


async def test_panel_lockout_after_wrong_tokens():
    async def state():
        return {}

    bot = SimpleNamespace(control=SimpleNamespace(state=state), is_ready=lambda: True)
    client = TestClient(TestServer(create_app(bot, "right")))
    await client.start_server()
    try:
        assert (await (await client.get("/healthz")).json())["ok"]
        for _ in range(8):
            assert (await client.get("/api/state", headers={"Authorization": "Bearer nope"})).status == 401
        # Locked out, even with the right token, until the window passes.
        assert (await client.get("/api/state", headers={"Authorization": "Bearer right"})).status == 429
    finally:
        await client.close()


async def test_memory_cap(settings):
    db = Database(settings.database_path)
    await db.open()
    store = MemoryStore(db, max_memories_per_user=3)
    await store.add_memory(1, "note", "keeps loving astronomy deeply", 5)
    await store.add_memory(1, "note", "minor detail about socks", 1)
    await store.add_memory(1, "note", "plays the violin on weekends", 3)
    await store.add_memory(1, "note", "works night shifts at a hospital", 4)
    contents = [m.content for m in await store.list_memories(1)]
    assert len(contents) == 3 and "minor detail about socks" not in contents
    await db.close()


async def test_http_200_error_body(provider, env):  # noqa: F811
    cfg = load_settings(load_dotenv_file=False)
    client = LiteRouterClient(cfg)
    provider.responses.append((200, {"error": {"message": "Rate limit exceeded for model"}}, {}))
    with pytest.raises(AIRateLimited):
        await client.chat([{"role": "user", "content": "hi"}])
    provider.responses.append((200, {"error": {"message": "model overloaded"}}, {}))
    with pytest.raises(AIError):
        await client.chat([{"role": "user", "content": "hi"}])
    await client.close()


async def test_story_retry_and_continue(provider, env):  # noqa: F811
    cfg = load_settings(load_dotenv_file=False)
    db = Database(cfg.database_path)
    await db.open()
    store = MemoryStore(db)
    pm = PersonalityManager(cfg.personalities_dir, "seris")
    pm.load()
    client = LiteRouterClient(cfg)
    extractor = MemoryExtractor(client, store, cfg)
    convo = ConversationService(cfg, client, store, pm, extractor)
    me = SimpleNamespace(id=ME, name="orion", display_name="orion")
    control = ControlService(SimpleNamespace(settings=cfg, store=store, conversation=convo, extractor=extractor,
                                             personalities=pm, get_user=lambda uid: me, is_owner_id=lambda u: False))

    provider.responses.append((200, _ok('Rain taps the window. Seris looks up. "you\'re late."'), {}))
    await control.rp_send("*walks in*")
    system = provider.requests[-1]["body"]["messages"]
    assert any("narrator and Seris" in m["content"] and "Never write orion's actions" in m["content"]
               for m in system if m["role"] == "system")

    provider.responses.append((200, _ok('Seris doesn\'t look up. "you\'re late again."'), {}))
    assert (await control.rp_retry()).startswith("Seris doesn't look up")
    msgs = (await control.rp_state())["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant"] and msgs[0]["text"] == "*walks in*"

    provider.responses.append((200, _ok("The kettle clicks off in the other room."), {}))
    await control.rp_continue()
    assert [m["role"] for m in (await control.rp_state())["messages"]] == ["user", "assistant", "assistant"]
    assert "carry the scene on" not in json.dumps((await control.rp_state())["messages"])
    await client.close()
    await db.close()
