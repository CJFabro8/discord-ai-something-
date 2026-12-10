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
    control.state = lambda: {"guilds": [], "maintenance": False}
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
