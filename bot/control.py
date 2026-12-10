"""Remote control ("puppet") for Seris: make her say things in text or voice.

Two front-ends share :class:`ControlService`:

* **DM commands** (works on a phone with nothing to install). Only users in
  CONTROL_USER_IDS (default 889978165055873134) and bot owners. Commands:

      say <channel> <text>        post <text> as Seris in a channel
      vc <text>                   say <text> out loud in her voice channel
      vm <channel> <text>         send <text> as a voice message
      ask <channel> <topic>       let Seris write something herself about <topic>
      join <voice channel>        join a voice channel (text replies go to its server's last channel)
      leave                       leave voice
      puppet <channel>            everything you DM her is posted (and spoken, if she's
                                  in voice there) as Seris, until "puppet off"
      where                       show servers, voice connections and puppet target
      control help                list commands

  <channel> can be a channel link (long-press channel -> Copy Link), a <#mention>
  or a channel ID.

* **Web control panel** (``bot/control_panel.py``), optional.

Everything Seris "says" this way is added to her conversation history so she
stays consistent afterwards.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

import discord

from bot.chat import SAFE_MENTIONS, split_message
from bot.memory import scope_for

if TYPE_CHECKING:
    from bot.client import SerisBot

log = logging.getLogger(__name__)

_LINK_RE = re.compile(r"discord(?:app)?\.com/channels/(\d+)/(\d+)")
_MENTION_RE = re.compile(r"<#(\d+)>")
_ID_RE = re.compile(r"\b(\d{17,20})\b")

HELP = """**Remote control** (DM me these)
`say <channel> <text>`: post as me
`vc <text>`: say it out loud in my voice channel
`vm <channel> <text>`: send it as a voice message
`ask <channel> <topic>`: I write something myself about it
`join <voice channel>` / `leave`
`puppet <channel>`: everything you DM me gets posted (and spoken if I'm in voice there) · `puppet off`
`where`: where I am
<channel> = channel link (long-press → Copy Link), #mention or ID."""


class ControlError(Exception):
    pass


def parse_target(text: str) -> tuple[int | None, str]:
    """Pull a channel reference (link, <#mention> or ID) off the front of ``text``. Returns (channel_id, rest)."""
    parts = text.strip().split(None, 1)
    if not parts:
        return None, ""
    first, rest = parts[0], (parts[1] if len(parts) > 1 else "")
    for regex, group in ((_LINK_RE, 2), (_MENTION_RE, 1), (_ID_RE, 1)):
        m = regex.search(first) if regex is _LINK_RE else regex.fullmatch(first)
        if m:
            return int(m.group(group)), rest.strip()
    return None, text.strip()


class ControlService:
    def __init__(self, bot: "SerisBot") -> None:
        self.bot = bot
        self.puppet_targets: dict[int, int] = {}  # controller user id -> channel id

    def allowed(self, user_id: int) -> bool:
        return user_id in self.bot.settings.control_user_ids or self.bot.is_owner_id(user_id)

    async def load(self) -> None:
        for uid in self.bot.settings.control_user_ids:
            value = await self.bot.store.get_flag(f"puppet:{uid}")
            if value and value.isdigit():
                self.puppet_targets[uid] = int(value)

    # ------------------------------------------------------------- lookups
    def text_channel(self, channel_id: int) -> discord.abc.GuildChannel:
        channel = self.bot.get_channel(channel_id)
        if not isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
            raise ControlError("I can't find that text channel (or I'm not in that server).")
        perms = channel.permissions_for(channel.guild.me)
        if not perms.send_messages:
            raise ControlError(f"I'm not allowed to send messages in #{channel.name}.")
        return channel

    def active_voice_guild(self, guild_id: int | None = None) -> discord.Guild:
        if guild_id is not None:
            guild = self.bot.get_guild(guild_id)
            if guild is None or not self.bot.voice.is_active(guild):
                raise ControlError("I'm not in a voice channel in that server.")
            return guild
        active = [g for g in self.bot.guilds if self.bot.voice.is_active(g)]
        if not active:
            raise ControlError("I'm not in any voice channel. Use `join <voice channel>` first.")
        return active[0]

    async def _voice_id(self, guild: discord.Guild | None) -> str | None:
        gs = await self.bot.store.guild_settings(guild.id if guild else None)
        personality = await self.bot.conversation.personality_for(guild.id if guild else None)
        return gs.get("voice_id") or personality.voice_id

    async def _record(self, guild: discord.Guild, channel_id: int, text: str, voice: bool = False) -> None:
        personality = await self.bot.conversation.personality_for(guild.id)
        await self.bot.conversation.record_assistant(
            scope_for(channel_id, 0, False), guild, channel_id, personality.name, text, voice
        )

    # ------------------------------------------------------------- actions
    async def say(self, channel_id: int, text: str, also_speak: bool = False) -> str:
        if not text.strip():
            raise ControlError("Nothing to say.")
        channel = self.text_channel(channel_id)
        for part in split_message(text):
            await channel.send(part, allowed_mentions=SAFE_MENTIONS)
        await self._record(channel.guild, channel.id, text)
        spoke = False
        if also_speak and self.bot.voice.is_active(channel.guild):
            await self.bot.voice.speak(channel.guild, text, voice_id=await self._voice_id(channel.guild))
            spoke = True
        return f"Posted in #{channel.name}" + (" and said it in voice" if spoke else "")

    async def speak(self, text: str, guild_id: int | None = None) -> str:
        if not text.strip():
            raise ControlError("Nothing to say.")
        guild = self.active_voice_guild(guild_id)
        await self.bot.voice.speak(guild, text, voice_id=await self._voice_id(guild))
        linked = self.bot.voice.linked_text_channel(guild.id)
        if linked:
            await self._record(guild, linked, text, voice=True)
        vc = self.bot.voice.voice_client(guild)
        return f"Saying it in {vc.channel.name if vc else 'voice'} ({guild.name})"

    async def voice_message(self, channel_id: int, text: str) -> str:
        from bot.media import make_voice_clip, send_voice_message, temp_path
        from bot.tts import clean_for_speech, limit_text

        reason = self.bot.media_unavailable("voice")
        if reason:
            raise ControlError(reason)
        channel = self.text_channel(channel_id)
        spoken, _ = limit_text(clean_for_speech(text), self.bot.settings.tts_max_chars)
        if not spoken:
            raise ControlError("Nothing speakable in that.")
        mp3 = temp_path(self.bot.settings.temp_audio_dir, "mp3")
        try:
            assert self.bot.voice.tts is not None
            await self.bot.voice.tts.synthesize(spoken, mp3, await self._voice_id(channel.guild))
            clip = await make_voice_clip(self.bot.voice.ffmpeg or "ffmpeg", mp3)
        finally:
            mp3.unlink(missing_ok=True)
        await send_voice_message(self.bot, channel.id, clip)
        await self._record(channel.guild, channel.id, text, voice=True)
        return f"Sent a voice message in #{channel.name}"

    async def ask(self, channel_id: int, topic: str, controller: discord.abc.User) -> str:
        """Seris writes something herself (in character) about a topic and posts it."""
        channel = self.text_channel(channel_id)
        result = await self.bot.conversation.respond(
            author=controller, guild=channel.guild, channel_id=channel.id, text=topic, record=False,
            bot_user_id=self.bot.user.id if self.bot.user else None,
            extra_instruction="Your owner privately asked you to post the following in this channel, in your own "
            "words and voice, as if it were your own idea. Don't mention being asked. Write only the message.",
        )
        await self.say(channel.id, result.text, also_speak=True)
        return f"Posted in #{channel.name}: {result.text[:200]}"

    async def join(self, voice_channel_id: int) -> str:
        channel = self.bot.get_channel(voice_channel_id)
        if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            raise ControlError("That isn't a voice channel I can see.")
        text_target = self.bot.voice.linked_text_channel(channel.guild.id) or getattr(channel, "id", None)
        await self.bot.voice.join(channel, text_target)
        return f"Joined {channel.name} ({channel.guild.name})"

    async def leave(self, guild_id: int | None = None) -> str:
        guilds = [self.bot.get_guild(guild_id)] if guild_id else [g for g in self.bot.guilds if self.bot.voice.is_active(g)]
        left = [g.name for g in guilds if g is not None and await self.bot.voice.leave(g)]
        return f"Left voice in {', '.join(left)}" if left else "I'm not in any voice channel."

    async def set_puppet(self, user_id: int, channel_id: int | None) -> str:
        if channel_id is None:
            self.puppet_targets.pop(user_id, None)
            await self.bot.store.set_flag(f"puppet:{user_id}", None)
            return "Puppet mode off. DMs are normal chat again."
        channel = self.text_channel(channel_id)
        self.puppet_targets[user_id] = channel.id
        await self.bot.store.set_flag(f"puppet:{user_id}", str(channel.id))
        return f"Puppet mode on: everything you DM me goes to #{channel.name} ({channel.guild.name}). `puppet off` to stop."

    def where(self, user_id: int) -> str:
        lines = []
        for g in self.bot.guilds:
            vc = self.bot.voice.voice_client(g)
            lines.append(f"• **{g.name}**" + (f" · in voice: {vc.channel.name}" if vc else ""))
        target = self.puppet_targets.get(user_id)
        ch = self.bot.get_channel(target) if target else None
        lines.append(f"Puppet target: {'#' + ch.name if ch else 'off'}")
        return "\n".join(lines) or "I'm not in any servers."

    def state(self) -> dict:
        """Snapshot for the web panel."""
        guilds = []
        for g in self.bot.guilds:
            me = g.me
            text = [
                {"id": str(c.id), "name": c.name}
                for c in g.text_channels
                if c.permissions_for(me).send_messages and c.permissions_for(me).view_channel
            ]
            voice = [
                {"id": str(c.id), "name": c.name}
                for c in g.voice_channels
                if c.permissions_for(me).connect
            ]
            vc = self.bot.voice.voice_client(g)
            guilds.append({
                "id": str(g.id), "name": g.name, "text_channels": text, "voice_channels": voice,
                "connected_voice": vc.channel.name if vc else None,
            })
        return {"guilds": guilds, "maintenance": self.bot.maintenance}


async def handle_dm_control(bot: "SerisBot", message: discord.Message) -> bool:
    """Run a remote-control DM command. Returns True if the message was handled."""
    control: ControlService = bot.control
    if message.guild is not None or not control.allowed(message.author.id):
        return False
    content = message.content.strip()
    word, _, rest = content.partition(" ")
    cmd = word.lower()
    try:
        if cmd in ("say", "vm", "ask", "puppet"):
            if cmd == "puppet" and rest.strip().lower() in ("off", "stop"):
                reply = await control.set_puppet(message.author.id, None)
            else:
                channel_id, text = parse_target(rest)
                if channel_id is None:
                    if cmd != "puppet":
                        return False  # e.g. "say something nice": normal chat, not a command
                    raise ControlError("Which channel? e.g. `puppet <channel link>` (see `control help`).")
                if cmd == "say":
                    reply = await control.say(channel_id, text, also_speak=False)
                elif cmd == "vm":
                    reply = await control.voice_message(channel_id, text)
                elif cmd == "ask":
                    reply = await control.ask(channel_id, text, message.author)
                else:
                    reply = await control.set_puppet(message.author.id, channel_id)
        elif cmd == "vc":
            reply = await control.speak(rest)
        elif cmd == "join":
            channel_id, _ = parse_target(rest)
            if channel_id is None:
                raise ControlError("Give me a voice channel link or ID.")
            reply = await control.join(channel_id)
        elif cmd == "leave" and not rest:
            reply = await control.leave()
        elif cmd == "where" and not rest:
            reply = control.where(message.author.id)
        elif content.lower() in ("control help", "controls", "remote help"):
            reply = HELP
        elif message.author.id in control.puppet_targets:
            # Puppet mode: relay the DM as Seris (and speak it if she's in voice in that server).
            reply = await control.say(control.puppet_targets[message.author.id], content, also_speak=True)
            try:
                await message.add_reaction("✅")
            except discord.HTTPException:
                pass
            return True
        else:
            return False
    except ControlError as exc:
        reply = f"⚠️ {exc}"
    except Exception as exc:
        log.exception("Remote control command failed")
        reply = f"⚠️ That failed: {type(exc).__name__}"
    try:
        await message.reply(reply[:1990], mention_author=False, allowed_mentions=SAFE_MENTIONS)
    except discord.HTTPException:
        pass
    return True
