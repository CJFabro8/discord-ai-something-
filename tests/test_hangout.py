"""Private hangout on the panel: chats are remembered like real events."""

import json
from types import SimpleNamespace

from bot.ai import LiteRouterClient, MemoryExtractor
from bot.chat import ConversationService
from bot.config import load_settings
from bot.control import ControlService
from bot.database import Database
from bot.memory import MemoryStore
from bot.personality import PersonalityManager
from tests.test_ai import _ok, provider  # noqa: F401

ME = 889978165055873134


async def test_hangout_flow(provider, env):  # noqa: F811
    cfg = load_settings(load_dotenv_file=False)
    db = Database(cfg.database_path)
    await db.open()
    store = MemoryStore(db)
    pm = PersonalityManager(cfg.personalities_dir, "seris")
    pm.load()
    client = LiteRouterClient(cfg)
    extractor = MemoryExtractor(client, store, cfg)
    convo = ConversationService(cfg, client, store, pm, extractor)
    me = SimpleNamespace(id=ME, name="orion", display_name="orion", global_name="orion")
    bot = SimpleNamespace(settings=cfg, store=store, conversation=convo, extractor=extractor, personalities=pm,
                          get_user=lambda uid: me, is_owner_id=lambda u: False)
    control = ControlService(bot)

    await control.rp_set_scene("Late-night drive, music on")
    provider.responses.append((200, _ok("*turns the music down* so where are we going"), {}))
    reply = await control.rp_send("anywhere, just drive")
    assert reply.startswith("*turns the music down*")
    system = provider.requests[-1]["body"]["messages"]
    assert any("Private time together (this is real)" in m["content"] and "Late-night drive" in m["content"]
               for m in system if m["role"] == "system")
    assert "## How you look" in system[0]["content"] and "silver-white hair" in system[0]["content"]

    state = await control.rp_state()
    assert state["scenario"] == "Late-night drive, music on" and len(state["messages"]) == 2
    assert "cross dangle earring" in state["about"]["appearance"]

    extraction = {"memories": [{"kind": "event", "content": "orion and Seris went on a late-night drive together.", "importance": 4}],
                  "relationship": None}
    provider.responses.append((200, _ok(json.dumps(extraction)), {}))
    msg = await control.rp_end()
    assert "Saved 1" in msg
    mems = await store.list_memories(ME)
    assert mems[0].content.startswith("orion and Seris went on a late-night drive") and not mems[0].private
    # Remembered in Discord servers too (not DM-private), and the session starts fresh.
    assert await store.retrieve(ME, "drive", 5, include_private=False)
    state = await control.rp_state()
    assert state["messages"] == [] and state["scenario"] == ""
    await client.close()
    await db.close()
