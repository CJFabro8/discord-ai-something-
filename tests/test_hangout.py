"""Story mode: a Narrator plays Seris; nothing is memorized until End & save."""

import json
from types import SimpleNamespace

import pytest

from bot.ai import LiteRouterClient, MemoryExtractor
from bot.chat import ConversationService
from bot.config import load_settings
from bot.control import ControlError, ControlService
from bot.database import Database
from bot.memory import MemoryStore
from bot.personality import PersonalityManager
from tests.test_ai import _ok, provider  # noqa: F401

ME = 889978165055873134


async def _control(cfg):
    db = Database(cfg.database_path)
    await db.open()
    store = MemoryStore(db)
    pm = PersonalityManager(cfg.personalities_dir, "seris")
    pm.load()
    client = LiteRouterClient(cfg)
    extractor = MemoryExtractor(client, store, cfg)
    convo = ConversationService(cfg, client, store, pm, extractor)
    me = SimpleNamespace(id=ME, name="orion", display_name="orion")
    bot = SimpleNamespace(settings=cfg, store=store, conversation=convo, extractor=extractor, ai=client,
                          personalities=pm, get_user=lambda uid: me, is_owner_id=lambda u: False)
    return db, client, store, ControlService(bot)


async def test_story_flow(provider, env):  # noqa: F811
    cfg = load_settings(load_dotenv_file=False)
    db, client, store, control = await _control(cfg)

    await control.rp_set_scene("Late-night drive, music on")
    provider.responses.append((200, _ok('Neon slides across the windshield. Seris turns the music down. "you\'re quiet tonight."'), {}))
    await control.rp_send("*rolls the window down*")
    body = provider.requests[-1]["body"]
    system = body["messages"][0]["content"]
    assert "You are the Narrator" in system and "Seris is a character you portray" in system
    assert "Late-night drive" in system and "silver-white hair" in system
    assert "Never write orion's actions" in system and "haven't known him long" in system
    assert body["messages"][1] == {"role": "user", "content": "orion: *rolls the window down*"}

    # Nothing memorized while playing.
    assert await store.count_memories(ME) == 0
    assert (await store.stats())["messages"] == 2  # only the story scratch log

    provider.responses.append((200, _ok("Seris glances over, smirking."), {}))
    assert (await control.rp_retry()) == "Seris glances over, smirking."
    provider.responses.append((200, _ok("A traffic light turns red ahead."), {}))
    await control.rp_continue()
    state = await control.rp_state()
    assert [m["role"] for m in state["messages"]] == ["user", "assistant", "assistant"]
    assert state["messages"][1]["name"] == "Narrator"

    provider.responses.append((200, _ok(json.dumps({"title": "Neon Drive", "summary": "orion and Seris drove through the city at night."})), {}))
    msg = await control.rp_end()
    assert "Neon Drive" in msg
    mems = await store.list_memories(ME)
    assert len(mems) == 1 and "Neon Drive" in mems[0].content and not mems[0].private
    state = await control.rp_state()
    assert state["messages"] == [] and state["scenario"] == ""
    assert state["saved"][0]["title"] == "Neon Drive"

    await control.rp_delete_saved(state["saved"][0]["id"])
    assert await store.count_memories(ME) == 0 and (await control.rp_state())["saved"] == []
    await client.close()
    await db.close()


async def test_discard_and_married(provider, env):  # noqa: F811
    cfg = load_settings(load_dotenv_file=False)
    db, client, store, control = await _control(cfg)
    await store.set_flag(f"husband_mode:{ME}", "1")
    provider.responses.append((200, _ok("The café is warm."), {}))
    await control.rp_send("hi")
    assert "are married" in provider.requests[-1]["body"]["messages"][0]["content"]
    await control.rp_discard()
    assert (await control.rp_state())["messages"] == [] and await store.count_memories(ME) == 0
    with pytest.raises(ControlError):
        await control.rp_end()
    await client.close()
    await db.close()


async def test_migration_wipes_old_hangout_data(tmp_path):
    path = tmp_path / "seris.db"
    db = Database(path)
    await db.open()
    await db.execute("INSERT INTO messages(scope, role, author_name, content, created_at) VALUES ('site:1','user','o','old',0)")
    await db.execute("INSERT INTO messages(scope, role, author_name, content, created_at) VALUES ('c:5','user','o','keep',0)")
    await db.execute("INSERT INTO flags(key, value, updated_at) VALUES ('hangout:1','{}',0)")
    await db.run(lambda c: c.execute("PRAGMA user_version=3"))
    await db.close()
    db = Database(path)
    await db.open()
    rows = await db.fetchall("SELECT scope FROM messages")
    assert [r["scope"] for r in rows] == ["c:5"]
    assert await db.fetchone("SELECT 1 FROM flags WHERE key='hangout:1'") is None
    await db.close()


async def test_story_model_switch(provider, env):  # noqa: F811
    cfg = load_settings(load_dotenv_file=False)
    db, client, store, control = await _control(cfg)
    # A model that fails the test call is rejected and not saved.
    provider.responses.append((404, {"error": {"message": "model not found"}}, {}))
    with pytest.raises(ControlError, match="didn't work"):
        await control.rp_set_model("nope-model")
    assert (await control.rp_models())["story_model"] is None
    # A working model is saved and used for the story only.
    provider.responses.append((200, _ok("ok"), {}))
    await control.rp_set_model("story-model-x")
    provider.responses.append((200, _ok("The rain starts."), {}))
    await control.rp_send("hi")
    assert provider.requests[-1]["body"]["model"] == "story-model-x"
    assert cfg.literouter_model == "test-model"  # normal chat model untouched
    msg = await control.rp_set_model("")
    assert "reset" in msg and (await control.rp_models())["story_model"] is None
    await client.close()
    await db.close()


async def test_style_presets_notes_and_mature_gate(provider, env):  # noqa: F811
    cfg = load_settings(load_dotenv_file=False)
    assert cfg.story_allow_mature is False
    db, client, store, control = await _control(cfg)
    state = await control.rp_presets()
    assert state["active"] == "default" and not state["mature_allowed"]
    assert next(p for p in state["presets"] if p["id"] == "mature")["locked"]
    with pytest.raises(ControlError, match="STORY_ALLOW_MATURE"):
        await control.rp_preset_action({"action": "select", "id": "mature"})

    await control.rp_preset_action({"action": "select", "id": "slowburn"})
    await control.rp_preset_action({"action": "notes", "text": "Write longer passages."})
    await control.rp_preset_action({"action": "save", "name": "Mine", "prompt": "Lots of city detail."})
    provider.responses.append((200, _ok("Night."), {}))
    await control.rp_send("hi")
    system = provider.requests[-1]["body"]["messages"][0]["content"]
    assert "Lots of city detail." in system and "Write longer passages." in system
    assert "no sexual content" in system
    custom = next(p for p in (await control.rp_presets())["presets"] if p["custom"])
    await control.rp_preset_action({"action": "delete", "id": custom["id"]})
    assert (await control.rp_presets())["active"] == "default"
    await client.close()
    await db.close()


async def test_mature_mode_when_allowed(provider, env):  # noqa: F811
    env.setenv("STORY_ALLOW_MATURE", "true")
    cfg = load_settings(load_dotenv_file=False)
    db, client, store, control = await _control(cfg)
    await control.rp_preset_action({"action": "select", "id": "mature"})
    provider.responses.append((200, _ok("The room is quiet."), {}))
    await control.rp_send("hi")
    system = provider.requests[-1]["body"]["messages"][0]["content"]
    assert "Mature mode" in system and "Every character is an adult" in system and "no sexual content" not in system
    provider.responses.append((200, _ok(json.dumps({"title": "Quiet Night", "summary": "orion and Seris spent the night talking."})), {}))
    await control.rp_end()
    assert "non-explicit" in provider.requests[-1]["body"]["messages"][0]["content"]
    mem = (await store.list_memories(ME))[0]
    assert mem.private  # never surfaced in servers
    await client.close()
    await db.close()
