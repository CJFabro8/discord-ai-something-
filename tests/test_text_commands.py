"""Chat commands: husband mode, maintenance mode, help."""

from types import SimpleNamespace

import pytest

from bot.ai import SpeakerContext, build_messages
from bot.database import Database
from bot.personality import PersonalityManager
from bot.text_commands import handle_text_command, normalize

HUSBAND = 889978165055873134
STRANGER = 111
OWNER = 222
BOT_ID = 999


class FakeMessage:
    def __init__(self, author_id, content, guild=True):
        self.author = SimpleNamespace(id=author_id, bot=False, display_name="User", name="user")
        self.content = content
        self.guild = object() if guild else None
        self.mentions = []
        self.replies = []

    async def reply(self, text, **kwargs):
        self.replies.append(text)


@pytest.fixture
async def bot(settings):
    from bot.client import SerisBot

    db = Database(settings.database_path)
    await db.open()
    pm = PersonalityManager(settings.personalities_dir, "seris")
    pm.load()
    b = SerisBot(settings, db, pm)
    b._connection.user = SimpleNamespace(id=BOT_ID)  # pretend we're logged in
    b.owner_id_set.add(OWNER)
    yield b
    await b.ai.close()
    await db.close()


def test_normalize():
    assert normalize(f"<@{BOT_ID}>  Husband Mode ON!", BOT_ID) == "husband mode on"
    assert normalize("seris maintenance off.", BOT_ID) == "seris maintenance off"


async def test_husband_mode_only_for_that_user(bot):
    assert HUSBAND in bot.settings.husband_user_ids
    m = FakeMessage(STRANGER, "husband mode on")
    assert await handle_text_command(bot, m)
    assert m.replies == ["not you babe"]
    assert not await bot.store.husband_mode(STRANGER)

    m = FakeMessage(HUSBAND, "Husband mode on")
    assert await handle_text_command(bot, m)
    assert await bot.store.husband_mode(HUSBAND)
    m = FakeMessage(HUSBAND, "husband mode status")
    await handle_text_command(bot, m)
    assert "on" in m.replies[0]
    await handle_text_command(bot, FakeMessage(HUSBAND, "husband mode off"))
    assert not await bot.store.husband_mode(HUSBAND)


async def test_husband_mode_changes_prompt(bot):
    p = bot.personalities.get(None)
    on = build_messages(p, SpeakerContext(HUSBAND, "Hubby", None, [], husband_mode=True), [], location="x", voice_mode=False, bot_user_id=1)
    off = build_messages(p, SpeakerContext(HUSBAND, "Hubby", None, []), [], location="x", voice_mode=False, bot_user_id=1)
    assert "Husband mode (active)" in on[0]["content"]
    assert "Husband mode" not in off[0]["content"]


async def test_maintenance_toggle_permissions_and_persistence(bot):
    m = FakeMessage(STRANGER, "seris maintenance on")
    assert await handle_text_command(bot, m)
    assert not bot.maintenance and m.replies == ["nice try"]

    m = FakeMessage(OWNER, "Seris maintenance on")
    assert await handle_text_command(bot, m)
    assert bot.maintenance
    assert await bot.store.get_flag("maintenance") == "1"  # survives restarts

    # While in maintenance, strangers get no reply at all.
    m = FakeMessage(STRANGER, "seris help")
    assert await handle_text_command(bot, m) and m.replies == []

    m = FakeMessage(HUSBAND, "seris maintenance off")  # allowed via MAINTENANCE_USER_IDS default
    assert await handle_text_command(bot, m)
    assert not bot.maintenance and await bot.store.get_flag("maintenance") is None


async def test_normal_messages_not_treated_as_commands(bot):
    assert not await handle_text_command(bot, FakeMessage(STRANGER, "what is husband mode?"))
    assert not await handle_text_command(bot, FakeMessage(STRANGER, "help"))  # bare 'help' needs a mention
    m = FakeMessage(STRANGER, "seris help")
    assert await handle_text_command(bot, m) and "Chat commands" in m.replies[0]
