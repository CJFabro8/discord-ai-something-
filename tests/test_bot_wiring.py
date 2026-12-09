"""Builds the real bot object and command tree without connecting to Discord."""

import pytest

from bot.database import Database
from bot.personality import PersonalityError, PersonalityManager, load_personality_file


async def test_command_tree_builds(settings):
    from bot.client import SerisBot
    from bot.commands import SerisCommands

    db = Database(settings.database_path)
    await db.open()
    pm = PersonalityManager(settings.personalities_dir, "seris")
    pm.load()
    bot = SerisBot(settings, db, pm)
    await bot.add_cog(SerisCommands(bot))
    names = {c.name for c in bot.tree.get_commands()}
    assert {"join", "leave", "speak", "voice", "personality", "reset", "status", "memory", "voicemessage", "song", "sfx"} <= names
    # Serialise every command exactly as it would be sent to Discord.
    payloads = [c.to_dict(bot.tree) for c in bot.tree.get_commands()]
    memory = next(p for p in payloads if p["name"] == "memory")
    assert {o["name"] for o in memory["options"]} >= {"view", "add", "forget", "clear", "export", "backup"}
    assert bot.intents.message_content and bot.intents.voice_states
    await bot.close()
    await db.close()


def test_all_personalities_valid(settings):
    pm = PersonalityManager(settings.personalities_dir, "seris")
    pm.load()
    assert pm.errors == []
    assert pm.get(None).key == "seris"
    assert pm.exists("noct")


def test_bad_personality_file(tmp_path):
    p = tmp_path / "broken.toml"
    p.write_text('name = "X"\n')
    with pytest.raises(PersonalityError, match="description"):
        load_personality_file(p)
