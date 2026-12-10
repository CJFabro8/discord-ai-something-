"""Remote control: DM commands, puppet mode and the web panel."""

from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.control import ControlService, handle_dm_control, parse_target
from bot.control_panel import create_app

ME = 889978165055873134


def test_parse_target():
    assert parse_target("https://discord.com/channels/1/222333444555666777 hello there") == (222333444555666777, "hello there")
    assert parse_target("<#222333444555666777> hi") == (222333444555666777, "hi")
    assert parse_target("222333444555666777 hi") == (222333444555666777, "hi")
    assert parse_target("something nice") == (None, "something nice")


class FakeControl(ControlService):
    def __init__(self):
        self.bot = SimpleNamespace(settings=SimpleNamespace(control_user_ids=frozenset({ME})), is_owner_id=lambda u: False)
        self.puppet_targets = {}
        self.calls = []

    async def say(self, channel_id, text, also_speak=False):
        self.calls.append(("say", channel_id, text, also_speak))
        return "Posted"

    async def speak(self, text, guild_id=None):
        self.calls.append(("speak", text))
        return "Saying it"

    async def set_puppet(self, user_id, channel_id):
        if channel_id is None:
            self.puppet_targets.pop(user_id, None)
        else:
            self.puppet_targets[user_id] = channel_id
        return "ok"


class DM:
    def __init__(self, author_id, content):
        self.guild = None
        self.author = SimpleNamespace(id=author_id)
        self.content = content
        self.replies, self.reactions = [], []

    async def reply(self, text, **kw):
        self.replies.append(text)

    async def add_reaction(self, e):
        self.reactions.append(e)


async def test_dm_commands_and_puppet():
    control = FakeControl()
    bot = SimpleNamespace(control=control)
    assert not await handle_dm_control(bot, DM(123, "say <#222333444555666777> hi"))  # not a controller
    assert await handle_dm_control(bot, DM(ME, "say <#222333444555666777> hello all"))
    assert control.calls[-1] == ("say", 222333444555666777, "hello all", False)
    assert not await handle_dm_control(bot, DM(ME, "say something nice"))  # normal chat
    assert await handle_dm_control(bot, DM(ME, "vc hey guys"))
    assert control.calls[-1] == ("speak", "hey guys")
    assert not await handle_dm_control(bot, DM(ME, "just chatting"))
    await handle_dm_control(bot, DM(ME, "puppet <#222333444555666777>"))
    m = DM(ME, "i'm seris now")
    assert await handle_dm_control(bot, m)
    assert control.calls[-1] == ("say", 222333444555666777, "i'm seris now", True) and m.reactions == ["✅"]
    await handle_dm_control(bot, DM(ME, "puppet off"))
    assert not await handle_dm_control(bot, DM(ME, "back to normal"))


async def test_web_panel_auth_and_actions():
    control = FakeControl()
    async def state():
        return {"guilds": [], "maintenance": False}

    async def history(channel_id, limit=20):
        return [{"role": "assistant", "name": "Seris", "text": f"hi from {channel_id}", "voice": False, "at": 0}]

    async def toggle(name, value, guild_id=None):
        control.calls.append(("toggle", name, value, guild_id))
        return f"{name} {'on' if value else 'off'}"

    control.state, control.history, control.toggle = state, history, toggle
    bot = SimpleNamespace(control=control, settings=SimpleNamespace(control_user_ids=frozenset({ME})))
    client = TestClient(TestServer(create_app(bot, "s3cret")))
    await client.start_server()
    try:
        assert (await client.get("/")).status == 200  # page itself is public; API needs the token
        assert (await client.get("/api/state")).status == 401
        assert (await client.get("/api/state", headers={"Authorization": "Bearer nope"})).status == 401
        h = {"Authorization": "Bearer s3cret"}
        assert (await (await client.get("/api/state", headers=h)).json())["guilds"] == []
        r = await client.post("/api/say", json={"channel_id": "222333444555666777", "text": "hi", "also_speak": True}, headers=h)
        assert (await r.json())["ok"] and control.calls[-1] == ("say", 222333444555666777, "hi", True)
        r = await client.post("/api/say", json={"text": "hi"}, headers=h)
        assert r.status == 400
        r = await client.get("/api/history?channel_id=5", headers=h)
        assert (await r.json())["messages"][0]["text"] == "hi from 5"
        assert (await client.get("/api/history", headers=h)).status == 400
        r = await client.post("/api/toggle", json={"name": "husband", "value": True, "guild_id": "7"}, headers=h)
        assert (await r.json())["message"] == "husband on" and control.calls[-1] == ("toggle", "husband", True, 7)
        page = await (await client.get("/")).text()
        assert "Husband mode" in page and "/api/history" in page
    finally:
        await client.close()


@pytest.mark.parametrize("raw,expected", [("8080", 8080), (None, None)])
def test_panel_port(env, raw, expected):
    from bot.config import load_settings

    if raw:
        env.setenv("CONTROL_PANEL_PORT", raw)
    for name in ("SERVER_PORT", "PORT"):
        env.delenv(name, raising=False)
    assert load_settings(load_dotenv_file=False).control_panel_port == expected


async def test_control_toggles_persist(settings):
    from bot.database import Database
    from bot.listen import VoiceListener
    from bot.memory import MemoryStore

    db = Database(settings.database_path)
    await db.open()
    store = MemoryStore(db)
    flags = {}

    async def set_maintenance(on):
        flags["maintenance"] = on

    bot = SimpleNamespace(settings=settings, store=store, listener=VoiceListener(None, frozenset({ME})),
                          set_maintenance=set_maintenance, is_owner_id=lambda u: False)
    c = ControlService(bot)
    assert "on" in await c.toggle("husband", True)
    assert await store.husband_mode(ME)
    await c.toggle("wake", True)
    assert bot.listener.needs_name(ME) and await store.get_flag(f"listen_require_name:{ME}") == "1"
    await c.toggle("autospeak", False, guild_id=9)
    assert (await store.guild_settings(9))["autospeak"] == 0
    await c.toggle("maintenance", True)
    assert flags["maintenance"] is True
    await db.close()
