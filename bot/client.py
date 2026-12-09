"""The Discord client: wires all components together and handles events."""

from __future__ import annotations

import asyncio
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands

from bot.ai import AIError, LiteRouterClient, MemoryExtractor
from bot.chat import SAFE_MENTIONS, ConversationService, message_to_text, split_message
from bot.config import Settings
from bot.database import Database, rotate_backups
from bot.listen import VoiceListener
from bot.memory import MemoryStore
from bot.stt import create_stt_provider
from bot.observer import Observer, ObserverStore
from bot.personality import PersonalityManager
from bot.tts import create_tts_provider
from bot.text_commands import MAINTENANCE_FLAG, handle_text_command
from bot.voice import VoiceError, VoiceManager

log = logging.getLogger(__name__)


NORMAL_ACTIVITY = discord.CustomActivity(name="Listening for a mention")
MAINTENANCE_ACTIVITY = discord.CustomActivity(name="🔧 Under maintenance")


class SerisTree(app_commands.CommandTree):
    """Blocks slash commands while maintenance mode is on (owners can still use /status)."""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        bot = interaction.client
        if interaction.guild is None and not bot.dm_allowed(interaction.user.id):
            try:
                await interaction.response.send_message("I only work inside servers.", ephemeral=True)
            except discord.HTTPException:
                pass
            return False
        if not getattr(bot, "maintenance", False):
            return True
        if interaction.command and interaction.command.name == "status" and bot.can_toggle_maintenance(interaction.user.id):
            return True
        try:
            await interaction.response.send_message(
                "🔧 Seris is under maintenance right now. Try again later.", ephemeral=True
            )
        except discord.HTTPException:
            pass
        return False


class SerisBot(commands.Bot):
    def __init__(self, settings: Settings, db: Database, personalities: PersonalityManager) -> None:
        intents = discord.Intents.default()
        intents.message_content = True  # privileged: enable in the Developer Portal
        intents.voice_states = True
        intents.members = False
        super().__init__(
            command_prefix=commands.when_mentioned,  # no prefix commands; slash commands only
            intents=intents,
            help_command=None,
            allowed_mentions=SAFE_MENTIONS,
            activity=NORMAL_ACTIVITY,
            tree_cls=SerisTree,
        )
        self.settings = settings
        self.db = db
        self.personalities = personalities
        self.store = MemoryStore(db, settings.history_retention_per_channel)
        self.ai = LiteRouterClient(settings)
        self.extractor = MemoryExtractor(self.ai, self.store, settings)
        self.observer = Observer(settings, ObserverStore(db), self.ai, self.store.get_flag)
        self.conversation = ConversationService(
            settings, self.ai, self.store, personalities, self.extractor, observer=self.observer
        )
        self.listener = VoiceListener(
            create_stt_provider(settings) if settings.voice_enabled else None,
            settings.listen_user_ids,
            enabled=settings.listen_enabled,
            silence_seconds=settings.listen_silence_seconds,
            threshold=settings.listen_threshold,
            require_name=settings.listen_require_name,
            names=tuple({"seris", personalities.get(None).name.lower()}),
        )
        self.listener.on_transcript = self._on_voice_transcript
        self.voice = VoiceManager(
            self,
            create_tts_provider(settings),
            settings.temp_audio_dir,
            max_concurrency=settings.tts_max_concurrency,
            max_chars=settings.tts_max_chars,
            chunk_chars=settings.tts_chunk_chars,
            idle_timeout=settings.voice_idle_timeout,
            listener=self.listener,
        )
        self.started_at = time.time()
        self.owner_id_set: set[int] = set(settings.owner_ids)
        self._background: list[asyncio.Task] = []
        self.last_backup: str | None = None
        self.maintenance = False

    # ----------------------------------------------------------------- setup
    async def setup_hook(self) -> None:
        from bot.commands import SerisCommands

        await self.add_cog(SerisCommands(self))
        self.voice.start()
        self.maintenance = (await self.store.get_flag(MAINTENANCE_FLAG)) == "1"
        if self.maintenance:
            log.warning("Starting in MAINTENANCE mode (type 'seris maintenance off' to enable the bot)")
        try:
            app = await self.application_info()
            if app.team:
                self.owner_id_set.update(m.id for m in app.team.members)
            elif app.owner:
                self.owner_id_set.add(app.owner.id)
        except discord.HTTPException:
            log.warning("Couldn't fetch application owner; only BOT_OWNER_IDS will count as owners")

        if self.settings.dev_guild_id:
            guild = discord.Object(id=self.settings.dev_guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("Synced %d slash commands to dev server %s", len(synced), self.settings.dev_guild_id)
        synced = await self.tree.sync()
        log.info("Synced %d global slash commands", len(synced))

        if self.settings.backup_interval_hours > 0 and self.settings.backup_keep > 0:
            self._background.append(asyncio.create_task(self._backup_loop()))
        self.observer.start()
        if not self.settings.gossip_guild_ids:
            log.info("GOSSIP_GUILD_IDS not set: Seris only gossips in DMs with GOSSIP_USER_IDS")

    def is_owner_id(self, user_id: int) -> bool:
        return user_id in self.owner_id_set

    def dm_allowed(self, user_id: int) -> bool:
        return user_id in self.settings.dm_allowed_user_ids

    def can_toggle_maintenance(self, user_id: int) -> bool:
        return self.is_owner_id(user_id) or user_id in self.settings.maintenance_user_ids

    async def set_maintenance(self, on: bool) -> None:
        """Disable (on=True) or re-enable the bot. Persisted, so it survives restarts."""
        self.maintenance = on
        await self.store.set_flag(MAINTENANCE_FLAG, "1" if on else None)
        if on:
            for guild in list(self.guilds):
                if guild.voice_client is not None:
                    await self.voice.leave(guild)
        await self._apply_presence()

    async def _apply_presence(self) -> None:
        try:
            if self.maintenance:
                await self.change_presence(status=discord.Status.dnd, activity=MAINTENANCE_ACTIVITY)
            else:
                await self.change_presence(status=discord.Status.online, activity=NORMAL_ACTIVITY)
        except Exception:  # not connected yet; on_ready will apply it
            pass

    async def close(self) -> None:
        log.info("Shutting down…")
        for task in self._background:
            task.cancel()
        self.observer.stop()
        try:
            await self.voice.shutdown()
        except Exception:
            log.exception("Error shutting down voice")
        await self.ai.close()
        await super().close()

    async def _backup_loop(self) -> None:
        interval = self.settings.backup_interval_hours * 3600
        backup_dir = self.settings.backup_dir
        await asyncio.sleep(60)  # let startup settle
        while True:
            try:
                existing = sorted(backup_dir.glob("seris-*.db")) if backup_dir.exists() else []
                newest_age = time.time() - existing[-1].stat().st_mtime if existing else None
                if newest_age is None or newest_age >= interval:
                    path = await rotate_backups(self.db, backup_dir, self.settings.backup_keep)
                    if path:
                        self.last_backup = path.name
                        log.info("Automatic backup written: %s", path)
                    wait = interval
                else:
                    self.last_backup = existing[-1].name
                    wait = interval - newest_age
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Automatic backup failed")
                wait = 3600
            await asyncio.sleep(max(60, wait))

    # ---------------------------------------------------------------- events
    async def on_ready(self) -> None:
        assert self.user is not None
        log.info("Logged in as %s (id %s) in %d servers", self.user, self.user.id, len(self.guilds))
        await self._apply_presence()

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await self.observer.store.delete_messages([payload.message_id])

    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        await self.observer.store.delete_messages(list(payload.message_ids))

    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
        if self.user and member.id == self.user.id:
            self.voice.handle_bot_voice_update(member.guild, after.channel)

    def _is_addressed(self, message: discord.Message) -> bool:
        assert self.user is not None
        if message.guild is None:
            return True
        if self.user in message.mentions:
            return True
        ref = message.reference
        if ref is not None and isinstance(ref.resolved, discord.Message) and ref.resolved.author.id == self.user.id:
            return True
        return message.channel.id in self.settings.chat_channel_ids

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or self.user is None or message.webhook_id is not None:
            return
        if message.type not in (discord.MessageType.default, discord.MessageType.reply):
            return
        if message.guild is None and not self.dm_allowed(message.author.id):
            return  # DMs are disabled except for DM_ALLOWED_USER_IDS
        if await handle_text_command(self, message):
            return
        if self.maintenance:
            return
        if self.observer.should_record(message):
            try:
                await self.observer.store.record(message, message_to_text(message, self.user))
            except Exception:
                log.exception("Failed to record server message")
        if not self._is_addressed(message):
            return
        if message.guild is not None:
            perms = message.channel.permissions_for(message.guild.me)
            if not perms.send_messages:
                return
        if self.conversation.on_cooldown(message.author.id):
            try:
                await message.add_reaction("⏳")
            except discord.HTTPException:
                pass
            return

        text = message_to_text(message, self.user)
        guild = message.guild
        speak_aloud = False
        if guild is not None and self.voice.is_active(guild):
            gs = await self.store.guild_settings(guild.id)
            linked = self.voice.linked_text_channel(guild.id)
            author_voice = getattr(message.author, "voice", None)
            vc = self.voice.voice_client(guild)
            in_same_vc = bool(author_voice and author_voice.channel and vc and author_voice.channel.id == vc.channel.id)
            speak_aloud = bool(gs.get("autospeak", 1)) and (message.channel.id == linked or in_same_vc)

        try:
            async with message.channel.typing():
                result = await self.conversation.respond(
                    author=message.author,
                    guild=guild,
                    channel_id=message.channel.id,
                    text=text,
                    voice_mode=speak_aloud,
                    bot_user_id=self.user.id,
                    message_id=message.id,
                )
        except AIError as exc:
            await self._safe_reply(message, f"*{exc}*")
            return
        except Exception:
            log.exception("Failed to generate a reply")
            await self._safe_reply(message, "*Something went wrong on my end. Please try again.*")
            return

        await self._send_reply(message, result.text)
        if speak_aloud and guild is not None:
            gs = await self.store.guild_settings(guild.id)
            voice_id = gs.get("voice_id") or result.personality.voice_id
            try:
                await self.voice.speak(guild, result.text, voice_id=voice_id)
            except VoiceError as exc:
                log.info("Not speaking reply: %s", exc)

    async def _on_voice_transcript(self, guild: discord.Guild, member: discord.Member, text: str) -> None:
        """Someone allowed spoke in voice: reply in the linked text channel and out loud."""
        if self.maintenance or not self.voice.is_active(guild):
            log.info("Ignoring voice transcript: %s", "maintenance mode" if self.maintenance else "not in voice")
            return
        vc = self.voice.voice_client(guild)
        member_channel = getattr(getattr(member, "voice", None), "channel", None)
        if vc is None or (member_channel is not None and member_channel.id != vc.channel.id):
            log.info("Ignoring voice transcript from %s: not in my voice channel", member.id)
            return
        channel_id = self.voice.linked_text_channel(guild.id)
        channel = self.get_channel(channel_id) if channel_id else None
        result = await self.conversation.respond(
            author=member,
            guild=guild,
            channel_id=channel_id or vc.channel.id,
            text=text,
            source="voice",
            voice_mode=True,
            bot_user_id=self.user.id if self.user else None,
        )
        gs = await self.store.guild_settings(guild.id)
        try:
            await self.voice.speak(guild, result.text, voice_id=gs.get("voice_id") or result.personality.voice_id)
        except VoiceError as exc:
            log.info("Couldn't speak voice reply: %s", exc)
        if isinstance(channel, discord.abc.Messageable):
            transcript = f"🎙️ **{member.display_name}:** {text}\n**{result.personality.name}:** {result.text}"
            for part in split_message(transcript):
                try:
                    await channel.send(part, allowed_mentions=SAFE_MENTIONS)
                except discord.HTTPException:
                    break

    async def _send_reply(self, message: discord.Message, text: str) -> None:
        parts = split_message(text)
        for i, part in enumerate(parts):
            try:
                if i == 0:
                    await message.reply(part, mention_author=False, allowed_mentions=SAFE_MENTIONS)
                else:
                    await message.channel.send(part, allowed_mentions=SAFE_MENTIONS)
            except discord.HTTPException as exc:
                if i == 0 and exc.code == 50035:  # original message deleted: send without reply
                    await message.channel.send(part, allowed_mentions=SAFE_MENTIONS)
                else:
                    log.warning("Failed to send reply part: %s", exc)
                    return

    async def _safe_reply(self, message: discord.Message, text: str) -> None:
        try:
            await message.reply(text, mention_author=False, allowed_mentions=SAFE_MENTIONS)
        except discord.HTTPException:
            pass
