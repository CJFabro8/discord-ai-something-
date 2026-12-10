"""Plain-text chat commands (typed as a normal message, no slash needed).

    husband mode on / off / status   only the user(s) in HUSBAND_USER_IDS
    seris maintenance on / off       bot owners + MAINTENANCE_USER_IDS
    seris help / seris commands      anyone

Messages are matched as a whole (case-insensitive). A leading @mention of the
bot and trailing punctuation are ignored, so "@Seris husband mode on!" works.
Switches are stored in SQLite, so they survive restarts.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

import discord

from bot.chat import SAFE_MENTIONS

if TYPE_CHECKING:
    from bot.client import SerisBot

log = logging.getLogger(__name__)

MAINTENANCE_FLAG = "maintenance"

HELP_TEXT = """**Chat commands** (just type them, no slash)
`seris help`: this list
`husband mode on` / `husband mode off` / `husband mode status`: only for my husband
`seris maintenance on` / `seris maintenance off`: switch me off/on (bot owners only)
`wake word off` / `wake word on` / `wake word status`: in voice, answer everything you say, or only when you say my name (voice-listening user only)

**Talking to me:** @mention me, reply to one of my messages, or DM me.

**Slash commands**
`/join` `/leave` `/speak`: voice
`/voice info|set|reset|list|autospeak|stop`: voice settings
`/personality list|info|set|reload`: personalities
`/memory view|add|forget|clear|export|backup`: what I remember about you
`/voicemessage` `/song` `/sfx`: voice messages, songs, sound effects
(or just ask me: "send me a voice message", "make a song about…", "make a sound effect of…")
`/reset`: clear our recent conversation
(my owner can also DM me `control help` to remote-control me)
`/status`: health and storage info"""


def normalize(content: str, bot_user_id: int) -> str:
    text = re.sub(rf"<@!?{bot_user_id}>", " ", content)
    text = " ".join(text.lower().split())
    return text.strip(" .!?~")


def husband_key(user_id: int) -> str:
    return f"husband_mode:{user_id}"


async def handle_text_command(bot: "SerisBot", message: discord.Message) -> bool:
    """Run a chat command if the message is one. Returns True if it was handled."""
    assert bot.user is not None
    cmd = normalize(message.content, bot.user.id)
    user_id = message.author.id

    if cmd in ("husband mode on", "husband mode off", "husband mode status"):
        if user_id not in bot.settings.husband_user_ids:
            if not bot.maintenance:
                await _reply(message, "not you babe")
            return True
        if cmd.endswith("status"):
            on = await bot.store.husband_mode(user_id)
            await _reply(message, "husband mode is on. you're stuck with me" if on else "husband mode is off")
            return True
        on = cmd.endswith("on")
        await bot.store.set_flag(husband_key(user_id), "1" if on else None)
        log.info("Husband mode %s for user %s", "enabled" if on else "disabled", user_id)
        if bot.maintenance:
            await _reply(message, f"husband mode {'on' if on else 'off'} (i'm in maintenance though)")
        else:
            await _reply(message, "husband mode on. hi husband 🖤" if on else "husband mode off. back to normal, babe")
        return True

    if cmd in ("seris maintenance on", "seris maintenance off"):
        if not bot.can_toggle_maintenance(user_id):
            if not bot.maintenance:
                await _reply(message, "nice try")
            return True
        on = cmd.endswith("on")
        if on == bot.maintenance:
            await _reply(message, f"maintenance is already {'on' if on else 'off'}")
            return True
        await bot.set_maintenance(on)
        log.warning("Maintenance mode %s by user %s", "ENABLED" if on else "disabled", user_id)
        await _reply(
            message,
            "🔧 maintenance on. i'm switching off. type `seris maintenance off` to bring me back"
            if on
            else "✅ maintenance off. i'm back",
        )
        return True

    wake = {
        "wake word on": True, "wake word off": False, "seris wake word on": True, "seris wake word off": False,
        "name required on": True, "name required off": False, "seris name required on": True, "seris name required off": False,
        "wake word status": None, "seris wake word status": None,
    }
    if cmd in wake:
        if user_id not in bot.settings.listen_user_ids:
            if not bot.maintenance:
                await _reply(message, "that's not your setting babe")
            return True
        if wake[cmd] is None:
            on = bot.listener.needs_name(user_id)
            await _reply(message, "in voice you have to say my name first" if on else "in voice i answer everything you say, no name needed")
            return True
        on = bool(wake[cmd])
        bot.listener.name_required_for[user_id] = on
        await bot.store.set_flag(f"listen_require_name:{user_id}", "1" if on else "0")
        await _reply(
            message,
            "ok. in voice i'll only answer when you say my name" if on
            else "ok. in voice i'll answer whatever you say, no name needed",
        )
        return True

    if cmd in ("seris help", "seris commands", "help") and (cmd != "help" or _addressed(bot, message)):
        if bot.maintenance:
            return True
        await _reply(message, HELP_TEXT)
        return True

    return False


def _addressed(bot: "SerisBot", message: discord.Message) -> bool:
    return message.guild is None or (bot.user is not None and bot.user in message.mentions)


async def _reply(message: discord.Message, text: str) -> None:
    try:
        await message.reply(text, mention_author=False, allowed_mentions=SAFE_MENTIONS)
    except discord.HTTPException:
        pass
