"""Slash commands: /join /leave /speak /voice /personality /reset /status /memory."""

from __future__ import annotations

import io
import json
import logging
import platform
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from bot.ai import AIError
from bot.chat import SAFE_MENTIONS, split_message
from bot.media import MediaError, send_voice_message
from bot.memory import MEMORY_KINDS, scope_for
from bot.personality import PersonalityError
from bot.tts import TTSError
from bot.voice import VoiceError

if TYPE_CHECKING:
    from bot.client import SerisBot

log = logging.getLogger(__name__)

GUILD_ONLY_CONTEXTS = app_commands.AppCommandContext(guild=True, dm_channel=False, private_channel=False)


def _ts(value: float | None) -> str:
    if not value:
        return "never"
    return f"<t:{int(value)}:R>"


def _fmt_bytes(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


class ConfirmView(discord.ui.View):
    def __init__(self, user_id: int) -> None:
        super().__init__(timeout=60)
        self.user_id = user_id
        self.confirmed: bool | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your confirmation.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Yes, delete it", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.confirmed = True
        await interaction.response.edit_message(content="Working on it…", view=None)
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _: discord.ui.Button) -> None:
        self.confirmed = False
        await interaction.response.edit_message(content="Cancelled — nothing was deleted.", view=None)
        self.stop()


async def _confirm(interaction: discord.Interaction, prompt: str) -> bool:
    view = ConfirmView(interaction.user.id)
    await interaction.response.send_message(prompt, view=view, ephemeral=True)
    await view.wait()
    if view.confirmed is None:
        try:
            await interaction.edit_original_response(content="Timed out — nothing was deleted.", view=None)
        except discord.HTTPException:
            pass
    return bool(view.confirmed)


def _can_manage(interaction: discord.Interaction, bot: "SerisBot") -> bool:
    if bot.is_owner_id(interaction.user.id):
        return True
    perms = getattr(interaction.user, "guild_permissions", None)
    return bool(perms and perms.manage_guild)


class SerisCommands(commands.Cog):
    def __init__(self, bot: "SerisBot") -> None:
        self.bot = bot

    async def cog_app_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        original = getattr(error, "original", error)
        if isinstance(original, (VoiceError, TTSError, AIError, PersonalityError, MediaError)):
            msg = str(original)
        elif isinstance(error, app_commands.CheckFailure):
            msg = "You don't have permission to use that here."
        else:
            log.exception("Slash command error", exc_info=original)
            msg = "Something went wrong running that command."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except discord.HTTPException:
            pass

    # ================================================================ voice
    @app_commands.command(name="join", description="Have Seris join your voice channel (or the one you pick).")
    @app_commands.describe(channel="Voice channel to join (defaults to the one you're in)")
    @app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
    async def join(self, interaction: discord.Interaction, channel: discord.VoiceChannel | None = None) -> None:
        assert interaction.guild is not None
        if channel is None:
            state = getattr(interaction.user, "voice", None)
            if not state or not state.channel:
                await interaction.response.send_message("Join a voice channel first, or pick one in the command.", ephemeral=True)
                return
            channel = state.channel  # type: ignore[assignment]
        await interaction.response.defer(thinking=True)
        await self.bot.voice.join(channel, interaction.channel_id)
        personality = await self.bot.conversation.personality_for(interaction.guild.id)
        listening = self.bot.listener.is_listening(interaction.guild.id)
        await interaction.followup.send(
            f"🎙️ Joined {channel.mention}. Mention me or reply to me in {interaction.channel.mention if interaction.channel else 'this channel'} "
            f"and I'll answer out loud. Use `/speak` to talk to me directly, and `/leave` when you're done."
            + ("\n👂 I can hear your mic too, so just talk to me." if listening else ""),
            allowed_mentions=SAFE_MENTIONS,
        )
        if personality.greeting:
            gs = await self.bot.store.guild_settings(interaction.guild.id)
            try:
                await self.bot.voice.speak(interaction.guild, personality.greeting, voice_id=gs.get("voice_id") or personality.voice_id)
            except VoiceError:
                pass

    @app_commands.command(name="leave", description="Have Seris leave the voice channel.")
    @app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
    async def leave(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        left = await self.bot.voice.leave(interaction.guild)
        await interaction.response.send_message("👋 Left the voice channel." if left else "I'm not in a voice channel.", ephemeral=not left)

    @app_commands.command(name="speak", description="Talk to Seris and hear the answer in voice (or have her read text aloud).")
    @app_commands.describe(message="What you want to say to Seris", repeat="Read your text aloud exactly instead of replying to it")
    @app_commands.allowed_contexts(guilds=True, dms=False, private_channels=False)
    async def speak(self, interaction: discord.Interaction, message: app_commands.Range[str, 1, 1500], repeat: bool = False) -> None:
        guild = interaction.guild
        assert guild is not None
        reason = self.bot.voice.unavailable_reason()
        if reason:
            await interaction.response.send_message(reason, ephemeral=True)
            return
        if self.bot.voice.is_busy(guild.id, self.bot.settings.voice_reply_cooldown):
            await interaction.response.send_message("hold on, let me finish talking first", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        if not self.bot.voice.is_active(guild):
            state = getattr(interaction.user, "voice", None)
            if not state or not state.channel:
                await interaction.followup.send("I'm not in a voice channel. Join one and use `/join` (or `/speak` again).")
                return
            await self.bot.voice.join(state.channel, interaction.channel_id)  # type: ignore[arg-type]
        gs = await self.bot.store.guild_settings(guild.id)
        name = interaction.user.display_name
        if repeat:
            personality = await self.bot.conversation.personality_for(guild.id)
            truncated = await self.bot.voice.speak(guild, message, voice_id=gs.get("voice_id") or personality.voice_id)
            await self.bot.store.add_message(
                scope=scope_for(interaction.channel_id, interaction.user.id, False),
                guild_id=guild.id,
                channel_id=interaction.channel_id,
                user_id=None,
                role="assistant",
                author_name=personality.name,
                content=f"(read aloud for {name}) {message}",
                source="voice",
            )
            note = " *(trimmed for length)*" if truncated else ""
            await interaction.followup.send(f"🔊 Reading aloud for **{name}**:{note}\n> {message[:1800]}", allowed_mentions=SAFE_MENTIONS)
            return
        result = await self.bot.conversation.respond(
            author=interaction.user,
            guild=guild,
            channel_id=interaction.channel_id,
            text=message,
            source="voice",
            voice_mode=True,
            bot_user_id=self.bot.user.id if self.bot.user else None,
        )
        truncated = await self.bot.voice.speak(guild, result.text, voice_id=gs.get("voice_id") or result.personality.voice_id)
        parts = split_message(f"**{name}:** {message}\n**{result.personality.name}:** {result.text}")
        for part in parts:
            await interaction.followup.send(part, allowed_mentions=SAFE_MENTIONS)
        if truncated:
            await interaction.followup.send("*(I only said the first part aloud — the rest is above.)*", ephemeral=True)

    # ---------------------------------------------------------------- /voice
    voice = app_commands.Group(
        name="voice", description="Voice and text-to-speech settings", allowed_contexts=GUILD_ONLY_CONTEXTS
    )

    @voice.command(name="info", description="Show the current voice settings.")
    async def voice_info(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        gs = await self.bot.store.guild_settings(interaction.guild.id)
        personality = await self.bot.conversation.personality_for(interaction.guild.id)
        vc = self.bot.voice.voice_client(interaction.guild)
        lines = [
            f"**TTS provider:** {self.bot.voice.tts.name if self.bot.voice.tts else 'not configured'}",
            f"**FFmpeg:** {'found' if self.bot.voice.ffmpeg else 'NOT found'}",
            f"**Voice ID in use:** `{gs.get('voice_id') or personality.voice_id or self.bot.settings.elevenlabs_voice_id or 'none'}`"
            + (" (server override)" if gs.get("voice_id") else " (personality)" if personality.voice_id else " (default)"),
            f"**Model:** `{self.bot.settings.elevenlabs_model}`",
            f"**Speak replies automatically in voice:** {'on' if gs.get('autospeak', 1) else 'off'}",
            f"**Connected to:** {vc.channel.mention if vc else 'no voice channel'}",
            "**Listening (mic → reply):** "
            + ("on" if self.bot.listener.is_listening(interaction.guild.id) else "available" if self.bot.listener.available
               else f"unavailable: {self.bot.listener.unavailable_reason()}"),
        ]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @voice.command(name="set", description="Use a different ElevenLabs voice in this server.")
    @app_commands.describe(voice_id="ElevenLabs voice ID (see /voice list)")
    async def voice_set(self, interaction: discord.Interaction, voice_id: app_commands.Range[str, 5, 64]) -> None:
        assert interaction.guild is not None
        if not _can_manage(interaction, self.bot):
            await interaction.response.send_message("You need the **Manage Server** permission to change my voice.", ephemeral=True)
            return
        if not voice_id.replace("-", "").replace("_", "").isalnum():
            await interaction.response.send_message("That doesn't look like a valid voice ID.", ephemeral=True)
            return
        await self.bot.store.update_guild_settings(interaction.guild.id, voice_id=voice_id)
        await interaction.response.send_message(f"Voice set to `{voice_id}` for this server.", ephemeral=True)

    @voice.command(name="reset", description="Go back to the default voice.")
    async def voice_reset(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        if not _can_manage(interaction, self.bot):
            await interaction.response.send_message("You need the **Manage Server** permission to change my voice.", ephemeral=True)
            return
        await self.bot.store.update_guild_settings(interaction.guild.id, voice_id=None)
        await interaction.response.send_message("Voice reset to the default.", ephemeral=True)

    @voice.command(name="list", description="List the ElevenLabs voices available to this account.")
    async def voice_list(self, interaction: discord.Interaction) -> None:
        if self.bot.voice.tts is None:
            await interaction.response.send_message(self.bot.voice.unavailable_reason() or "Voice is unavailable.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        voices = await self.bot.voice.tts.list_voices()
        if not voices:
            await interaction.followup.send("No voices found.", ephemeral=True)
            return
        lines = [f"`{vid}` — {label}" for vid, label in voices[:40]]
        for part in split_message("\n".join(lines), 1900):
            await interaction.followup.send(part, ephemeral=True)

    @voice.command(name="autospeak", description="Turn automatic spoken replies on or off while I'm in voice.")
    async def voice_autospeak(self, interaction: discord.Interaction, enabled: bool) -> None:
        assert interaction.guild is not None
        if not _can_manage(interaction, self.bot):
            await interaction.response.send_message("You need the **Manage Server** permission for that.", ephemeral=True)
            return
        await self.bot.store.update_guild_settings(interaction.guild.id, autospeak=int(enabled))
        await interaction.response.send_message(f"Automatic spoken replies are now **{'on' if enabled else 'off'}**.", ephemeral=True)

    @voice.command(name="stop", description="Stop talking and clear anything queued.")
    async def voice_stop(self, interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        await self.bot.voice.stop_speaking(interaction.guild)
        await interaction.response.send_message("🤐 Stopped.", ephemeral=True)

    # ========================================================== /personality
    personality = app_commands.Group(name="personality", description="View or change Seris's personality")

    async def _personality_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        current = current.lower()
        return [
            app_commands.Choice(name=f"{p.name} ({p.key})", value=p.key)
            for p in self.bot.personalities.all()
            if current in p.key or current in p.name.lower()
        ][:25]

    @personality.command(name="list", description="List available personalities.")
    async def personality_list(self, interaction: discord.Interaction) -> None:
        active = await self.bot.conversation.personality_for(interaction.guild_id)
        lines = []
        for p in self.bot.personalities.all():
            marker = "▶️" if p.key == active.key else "•"
            summary = " ".join(p.description.split())[:120]
            lines.append(f"{marker} **{p.name}** (`{p.key}`) — {summary}")
        if self.bot.personalities.errors:
            lines.append("\n⚠️ Some files failed to load: " + "; ".join(self.bot.personalities.errors)[:500])
        await interaction.response.send_message("\n".join(lines)[:1990], ephemeral=True)

    @personality.command(name="set", description="Switch the active personality for this server.")
    @app_commands.describe(name="Personality to use")
    @app_commands.autocomplete(name=_personality_autocomplete)
    async def personality_set(self, interaction: discord.Interaction, name: str) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Personalities are set per server — use this inside a server.", ephemeral=True)
            return
        if not _can_manage(interaction, self.bot):
            await interaction.response.send_message("You need the **Manage Server** permission to change my personality.", ephemeral=True)
            return
        if not self.bot.personalities.exists(name):
            await interaction.response.send_message(f"No personality called `{name}`. Try `/personality list`.", ephemeral=True)
            return
        p = self.bot.personalities.get(name)
        await self.bot.store.update_guild_settings(interaction.guild.id, personality=p.key)
        await interaction.response.send_message(f"Personality switched to **{p.name}**.")

    @personality.command(name="info", description="Show details of a personality.")
    @app_commands.autocomplete(name=_personality_autocomplete)
    async def personality_info(self, interaction: discord.Interaction, name: str | None = None) -> None:
        p = self.bot.personalities.get(name) if name else await self.bot.conversation.personality_for(interaction.guild_id)
        embed = discord.Embed(title=p.name, description=p.description[:1000], color=0x9B6BFF)
        if p.traits:
            embed.add_field(name="Traits", value="\n".join(f"• {t}" for t in p.traits)[:1000], inline=False)
        if p.speech_patterns:
            embed.add_field(name="Speech", value="\n".join(f"• {s}" for s in p.speech_patterns)[:1000], inline=False)
        if p.response_style:
            embed.add_field(name="Response style", value=p.response_style[:1000], inline=False)
        embed.set_footer(text=f"File: config/personalities/{p.key}.toml")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @personality.command(name="reload", description="Reload personality files from disk (after editing them).")
    async def personality_reload(self, interaction: discord.Interaction) -> None:
        if not _can_manage(interaction, self.bot):
            await interaction.response.send_message("You need the **Manage Server** permission for that.", ephemeral=True)
            return
        self.bot.personalities.load()
        names = ", ".join(p.key for p in self.bot.personalities.all())
        msg = f"Reloaded personalities: {names}."
        if self.bot.personalities.errors:
            msg += "\n⚠️ Errors: " + "; ".join(self.bot.personalities.errors)
        await interaction.response.send_message(msg[:1990], ephemeral=True)

    # ================================================================ /reset
    @app_commands.command(name="reset", description="Clear the recent conversation (or everything I know about you).")
    @app_commands.describe(what="What to reset")
    @app_commands.choices(
        what=[
            app_commands.Choice(name="This conversation's recent context (memories are kept)", value="conversation"),
            app_commands.Choice(name="Everything about me: memories, messages and profile", value="everything"),
        ]
    )
    async def reset(self, interaction: discord.Interaction, what: str = "conversation") -> None:
        if what == "everything":
            ok = await _confirm(
                interaction,
                "⚠️ This permanently deletes **all** your long-term memories, your stored messages and your profile. Continue?",
            )
            if ok:
                mems, msgs = await self.bot.store.forget_everything(interaction.user.id)
                await interaction.edit_original_response(content=f"Done. Deleted {mems} memories and {msgs} messages. It's like we just met.")
            return
        scope = scope_for(interaction.channel_id, interaction.user.id, interaction.guild is None)
        await self.bot.store.reset_scope(scope)
        await interaction.response.send_message(
            "🧹 Fresh start! I've cleared the recent conversation here. (Long-term memories are untouched — see `/memory`.)"
        )

    # =============================================================== /status
    @app_commands.command(name="status", description="Show Seris's health, storage and configuration.")
    async def status(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        bot = self.bot
        stats = await bot.store.stats()
        meta = await bot.db.meta()
        personality = await bot.conversation.personality_for(interaction.guild_id)
        created = float(meta.get("created_at", 0) or 0)
        latency = f"{bot.latency * 1000:.0f} ms" if bot.latency == bot.latency else "n/a"  # NaN check
        vc = bot.voice.voice_client(interaction.guild) if interaction.guild else None
        embed = discord.Embed(title=f"{personality.name} — status", color=0x57F287)
        embed.add_field(name="Uptime", value=f"since {_ts(bot.started_at)}", inline=True)
        embed.add_field(name="Gateway latency", value=latency, inline=True)
        embed.add_field(name="Servers", value=str(len(bot.guilds)), inline=True)
        embed.add_field(
            name="AI",
            value=f"Model `{bot.settings.literouter_model}`\n"
            + (f"Last reply took {bot.ai.last_latency:.1f}s\n" if bot.ai.last_latency else "")
            + (f"Last error: {bot.ai.last_error}" if bot.ai.last_error else "No recent errors"),
            inline=False,
        )
        embed.add_field(
            name="Memory database",
            value=(
                f"Path `{bot.db.path}` ({_fmt_bytes(bot.db.file_size())})\n"
                f"Created {_ts(created)} · ID `{meta.get('instance_id', '?')}`\n"
                f"{stats['users']} people · {stats['memories']} memories · {stats['messages']} messages\n"
                f"Last backup: {bot.last_backup or 'none yet'}"
            ),
            inline=False,
        )
        embed.add_field(
            name="Voice",
            value=(
                f"TTS: {bot.voice.tts.name if bot.voice.tts else 'not configured'} · FFmpeg: {'yes' if bot.voice.ffmpeg else 'missing'}\n"
                f"Connected: {vc.channel.mention if vc else 'no'}"
            ),
            inline=False,
        )
        obs = await bot.observer.store.stats()
        gossip_here = bot.observer.gossip_allowed(interaction.guild_id, interaction.user.id)
        embed.add_field(
            name="Server awareness",
            value=f"{obs['observed']} recent messages from {obs['servers']} servers · {obs['digests']} server diary entries\n"
            f"Gossip allowed here: {'yes' if gossip_here else 'no'}",
            inline=False,
        )
        mine = await bot.store.count_memories(interaction.user.id)
        embed.add_field(name="You", value=f"I have {mine} memories about you.", inline=False)
        embed.set_footer(text=f"Personality: {personality.key} · Python {platform.python_version()} · discord.py {discord.__version__}")
        await interaction.followup.send(embed=embed, ephemeral=True)

    # ============================================================ creative
    async def _media_precheck(self, interaction: discord.Interaction, kind: str) -> bool:
        reason = self.bot.media_unavailable(kind)
        if reason:
            await interaction.response.send_message(reason, ephemeral=True)
            return False
        wait = self.bot.media_cooldown_left(interaction.user.id, kind)
        if wait:
            await interaction.response.send_message(f"give me {wait:.0f}s, still recovering from the last one", ephemeral=True)
            return False
        return True

    @app_commands.command(name="voicemessage", description="Get a voice message from Seris.")
    @app_commands.describe(message="What to say to her (or what you want her to say)")
    async def voicemessage(self, interaction: discord.Interaction, message: app_commands.Range[str, 1, 1000]) -> None:
        if not await self._media_precheck(interaction, "voice"):
            return
        await interaction.response.defer(thinking=True)
        clip, _ = await self.bot.make_voice_message(
            author=interaction.user, guild=interaction.guild, channel_id=interaction.channel_id,
            text=message, message_id=None,
        )
        await interaction.followup.send(f"🎙️ **{interaction.user.display_name}:** {message[:1800]}", allowed_mentions=SAFE_MENTIONS)
        await send_voice_message(self.bot, interaction.channel_id, clip)

    @app_commands.command(name="song", description="Have Seris make a song.")
    @app_commands.describe(prompt="Style, mood, topic, lyrics idea…", seconds="Length in seconds")
    async def song(
        self, interaction: discord.Interaction, prompt: app_commands.Range[str, 3, 1500],
        seconds: app_commands.Range[int, 10, 300] | None = None,
    ) -> None:
        if not await self._media_precheck(interaction, "song"):
            return
        await interaction.response.defer(thinking=True)
        text = f"{prompt} ({min(seconds, self.bot.settings.music_max_seconds)} seconds)" if seconds else prompt
        path, caption = await self.bot.make_creation(
            "song", author=interaction.user, guild=interaction.guild, channel_id=interaction.channel_id,
            text=text, message_id=None,
        )
        try:
            await interaction.followup.send(
                f"**{interaction.user.display_name}:** make a song: {prompt[:300]}\n{split_message(caption, 1500)[0]}",
                file=discord.File(path, filename="seris-song.mp3"), allowed_mentions=SAFE_MENTIONS,
            )
        finally:
            path.unlink(missing_ok=True)

    @app_commands.command(name="sfx", description="Have Seris make a sound effect.")
    @app_commands.describe(prompt="What it should sound like", seconds="Length (1-22 seconds)")
    async def sfx(
        self, interaction: discord.Interaction, prompt: app_commands.Range[str, 3, 500],
        seconds: app_commands.Range[int, 1, 22] | None = None,
    ) -> None:
        if not await self._media_precheck(interaction, "sfx"):
            return
        await interaction.response.defer(thinking=True)
        text = f"{prompt} ({seconds} seconds)" if seconds else prompt
        path, caption = await self.bot.make_creation(
            "sfx", author=interaction.user, guild=interaction.guild, channel_id=interaction.channel_id,
            text=text, message_id=None,
        )
        try:
            await interaction.followup.send(
                split_message(caption, 1900)[0], file=discord.File(path, filename="seris-sfx.mp3"),
                allowed_mentions=SAFE_MENTIONS,
            )
        finally:
            path.unlink(missing_ok=True)

    # =============================================================== /memory
    memory = app_commands.Group(name="memory", description="See and manage what Seris remembers about you")

    @memory.command(name="view", description="See what I remember about you (only you can see this).")
    @app_commands.describe(page="Page number")
    async def memory_view(self, interaction: discord.Interaction, page: app_commands.Range[int, 1, 100] = 1) -> None:
        per_page = 12
        total = await self.bot.store.count_memories(interaction.user.id)
        items = await self.bot.store.list_memories(interaction.user.id, limit=per_page, offset=(page - 1) * per_page)
        profile = await self.bot.store.get_user(interaction.user.id)
        if not items and page == 1:
            await interaction.response.send_message(
                "I don't have any long-term memories about you yet. Chat with me and I'll remember what matters — "
                "or add something with `/memory add`.",
                ephemeral=True,
            )
            return
        pages = max(1, (total + per_page - 1) // per_page)
        embed = discord.Embed(title=f"What I remember about {interaction.user.display_name}", color=0x9B6BFF)
        if profile and profile.get("relationship"):
            embed.description = f"*{profile['relationship']}*"
        for m in items:
            stars = "★" * m.importance + "☆" * (5 - m.importance)
            private = " 🔒" if m.private else ""
            embed.add_field(name=f"#{m.id} · {m.kind} · {stars}{private}", value=m.content[:1000], inline=False)
        embed.set_footer(text=f"Page {page}/{pages} · {total} memories · 🔒 = learned in DMs, never used in servers · /memory forget <id>")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @memory.command(name="add", description="Tell me something to remember about you.")
    @app_commands.describe(text="What to remember", kind="Type of memory", importance="1 (minor) to 5 (very important)")
    @app_commands.choices(kind=[app_commands.Choice(name=k, value=k) for k in MEMORY_KINDS])
    async def memory_add(
        self,
        interaction: discord.Interaction,
        text: app_commands.Range[str, 3, 400],
        kind: str = "note",
        importance: app_commands.Range[int, 1, 5] = 4,
    ) -> None:
        await self.bot.store.touch_user(interaction.user.id, interaction.user.display_name, count_message=False)
        mem_id, created = await self.bot.store.add_memory(
            interaction.user.id, kind, text, importance, private=interaction.guild is None
        )
        verb = "Got it, I'll remember that" if created else "Updated what I knew"
        await interaction.response.send_message(f"{verb} (memory #{mem_id}).", ephemeral=True)

    @memory.command(name="forget", description="Delete one memory by its number (see /memory view).")
    async def memory_forget(self, interaction: discord.Interaction, memory_id: int) -> None:
        ok = await self.bot.store.forget(interaction.user.id, memory_id)
        await interaction.response.send_message(
            f"Forgotten memory #{memory_id}." if ok else f"I couldn't find memory #{memory_id} among yours.", ephemeral=True
        )

    @memory.command(name="clear", description="Delete ALL my long-term memories about you.")
    async def memory_clear(self, interaction: discord.Interaction) -> None:
        if await _confirm(interaction, "⚠️ Delete **all** long-term memories I have about you? This can't be undone."):
            n = await self.bot.store.clear_memories(interaction.user.id)
            await interaction.edit_original_response(content=f"Cleared {n} memories.")

    @memory.command(name="export", description="Download everything I store about you as a JSON file.")
    async def memory_export(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        data = await self.bot.store.export_user(interaction.user.id)
        payload = json.dumps(data, indent=2, ensure_ascii=False, default=str).encode("utf-8")
        file = discord.File(io.BytesIO(payload), filename=f"seris-memories-{interaction.user.id}.json")
        await interaction.followup.send("Here's everything I have stored about you.", file=file, ephemeral=True)

    @memory.command(name="backup", description="(Bot owner) Make a full database backup now and send it to you.")
    async def memory_backup(self, interaction: discord.Interaction) -> None:
        if not self.bot.is_owner_id(interaction.user.id):
            await interaction.response.send_message("Only the bot owner can make full backups.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        path = await self.bot.db.backup_to(self.bot.settings.backup_dir / f"seris-manual-{stamp}.db")
        size = path.stat().st_size
        self.bot.last_backup = path.name
        msg = f"Backup saved on the server at `{path}` ({_fmt_bytes(size)})."
        limit = interaction.guild.filesize_limit if interaction.guild else 10 * 1024 * 1024
        if size < min(limit, 10 * 1024 * 1024) - 4096:
            await interaction.followup.send(
                msg + "\nA copy is attached — save it somewhere safe (e.g. the Files app). **It contains everyone's memories; don't share it.**",
                file=discord.File(path, filename=path.name),
                ephemeral=True,
            )
        else:
            await interaction.followup.send(msg + "\nIt's too large to attach; download it with your host's file manager.", ephemeral=True)
