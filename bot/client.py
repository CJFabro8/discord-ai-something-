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
from bot.media import (
    ElevenLabsMedia,
    MediaError,
    detect_media_request,
    make_voice_clip,
    requested_seconds,
    send_voice_message,
    temp_path,
)
from bot.control import ControlService, handle_dm_control
from bot.memory import MemoryStore
from bot.vision import ScreenFrame, ScreenWatch, attachment_data_url, image_attachments, mentions_screen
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
        self.store = MemoryStore(db, settings.history_retention_per_channel, settings.memory_max_per_user)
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
        self.listener.is_busy = lambda gid: self.voice.is_busy(gid, self.settings.voice_reply_cooldown)
        if settings.listen_enabled:
            from bot import dave_fix

            dave_fix.install()
        self.media = ElevenLabsMedia(settings.elevenlabs_api_key) if (settings.elevenlabs_api_key and settings.media_enabled) else None
        self._media_last: dict[int, float] = {}
        self.control = ControlService(self)
        self._panel_runner = None
        self.screen = ScreenWatch(
            settings.screen_webhook_ids, settings.screen_owner_ids,
            settings.screen_min_interval, settings.screen_context_seconds,
        )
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
        for uid in self.settings.listen_user_ids:
            value = await self.store.get_flag(f"listen_require_name:{uid}")
            if value is not None:
                self.listener.name_required_for[uid] = value == "1"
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
        await self.control.load()
        if self.settings.control_panel_token:
            if self.settings.control_panel_port:
                from bot.control_panel import start_panel

                try:
                    self._panel_runner = await start_panel(
                        self, self.settings.control_panel_token, self.settings.control_panel_port
                    )
                except OSError as exc:
                    log.error("Couldn't start control panel on port %s: %s", self.settings.control_panel_port, exc)
            else:
                log.warning("CONTROL_PANEL_TOKEN is set but no port (CONTROL_PANEL_PORT / SERVER_PORT / PORT)")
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
        if self._panel_runner is not None:
            await self._panel_runner.cleanup()
        try:
            await self.voice.shutdown()
        except Exception:
            log.exception("Error shutting down voice")
        await self.ai.close()
        if self.media:
            await self.media.close()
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
        if self.user is not None and self.screen.is_frame(message):
            if not self.maintenance:
                await self._handle_screen_frame(message)
            return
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
        if await handle_dm_control(self, message):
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
        kind = detect_media_request(text)
        if kind is not None:
            await self._handle_media_message(message, kind, text)
            return
        speak_aloud = False
        if guild is not None and self.voice.is_active(guild):
            gs = await self.store.guild_settings(guild.id)
            linked = self.voice.linked_text_channel(guild.id)
            author_voice = getattr(message.author, "voice", None)
            vc = self.voice.voice_client(guild)
            in_same_vc = bool(author_voice and author_voice.channel and vc and author_voice.channel.id == vc.channel.id)
            speak_aloud = bool(gs.get("autospeak", 1)) and (message.channel.id == linked or in_same_vc)
            if speak_aloud and self.voice.is_busy(guild.id, self.settings.voice_reply_cooldown):
                # Request cooldown: let her finish what she's saying before taking another spoken request.
                try:
                    await message.add_reaction("⏳")
                except discord.HTTPException:
                    pass
                return

        if speak_aloud and guild is not None:
            self.voice.begin_reply(guild.id)
        try:
            async with message.channel.typing():
                images = await self._images_for(message)
                result = await self.conversation.respond(
                    author=message.author,
                    guild=guild,
                    channel_id=message.channel.id,
                    text=text,
                    voice_mode=speak_aloud,
                    bot_user_id=self.user.id,
                    message_id=message.id,
                    images=images,
                )
        except AIError as exc:
            if speak_aloud and guild is not None:
                self.voice.end_reply(guild.id)
            await self._safe_reply(message, f"*{exc}*")
            return
        except Exception:
            if speak_aloud and guild is not None:
                self.voice.end_reply(guild.id)
            log.exception("Failed to generate a reply")
            await self._safe_reply(message, "*Something went wrong on my end. Please try again.*")
            return

        await self._send_reply(message, result.text)
        if speak_aloud and guild is not None:
            gs = await self.store.guild_settings(guild.id)
            voice_id = gs.get("voice_id") or result.personality.voice_id
            try:
                await self.voice.speak(guild, result.text, voice_id=voice_id, model=self.settings.voice_tts_model)
            except VoiceError as exc:
                log.info("Not speaking reply: %s", exc)
            finally:
                self.voice.end_reply(guild.id)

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
        started = time.monotonic()
        gs = await self.store.guild_settings(guild.id)
        personality = await self.conversation.personality_for(guild.id)
        voice_id = gs.get("voice_id") or personality.voice_id
        first_spoken: list[float] = []

        async def speak_sentence(sentence: str) -> None:
            # Called as soon as each sentence is generated, so she starts talking before the reply is finished.
            if not first_spoken:
                first_spoken.append(time.monotonic() - started)
            try:
                await self.voice.speak(guild, sentence, voice_id=voice_id, model=self.settings.voice_tts_model)
            except VoiceError as exc:
                log.info("Couldn't speak voice reply: %s", exc)

        streaming = self.settings.voice_streaming
        self.voice.begin_reply(guild.id)
        try:
            result = await self.conversation.respond(
                author=member,
                guild=guild,
                channel_id=channel_id or vc.channel.id,
                text=text,
                source="voice",
                voice_mode=True,
                bot_user_id=self.user.id if self.user else None,
                images=self._screen_images(guild.id, member.id) if mentions_screen(text) else None,
                on_sentence=speak_sentence if streaming else None,
                max_tokens=self.settings.voice_max_tokens,
            )
            if not streaming:
                await speak_sentence(result.text)
        finally:
            self.voice.end_reply(guild.id)
        log.info(
            "Voice reply: first audio queued after %.1fs, full reply after %.1fs",
            first_spoken[0] if first_spoken else -1, time.monotonic() - started,
        )
        if isinstance(channel, discord.abc.Messageable):
            transcript = f"🎙️ **{member.display_name}:** {text}\n**{result.personality.name}:** {result.text}"
            for part in split_message(transcript):
                try:
                    await channel.send(part, allowed_mentions=SAFE_MENTIONS)
                except discord.HTTPException:
                    break

    # ------------------------------------------------------------- vision
    def _screen_images(self, guild_id: int | None, user_id: int) -> list[str] | None:
        if not self.settings.vision_enabled:
            return None
        frame = self.screen.latest_for(guild_id, user_id)
        return [frame] if frame else None

    async def _images_for(self, message: discord.Message) -> list[str] | None:
        """Images attached to (or replied-to by) this message, else the user's live screen frame."""
        if not self.settings.vision_enabled:
            return None
        atts = image_attachments(message)
        ref = message.reference.resolved if message.reference else None
        if not atts and isinstance(ref, discord.Message):
            atts = image_attachments(ref)
        urls = [u for u in [await attachment_data_url(a) for a in atts] if u]
        if urls:
            return urls
        return self._screen_images(message.guild.id if message.guild else None, message.author.id)

    async def _handle_screen_frame(self, message: discord.Message) -> None:
        """A snapshot from tools/screen_watch.py: remember it and maybe comment."""
        guild = message.guild
        assert guild is not None
        atts = image_attachments(message, 1)
        if not atts or not self.settings.vision_enabled:
            return
        data_url = await attachment_data_url(atts[0])
        try:
            await message.delete()  # keep the channel tidy (needs Manage Messages)
        except discord.HTTPException:
            pass
        if not data_url:
            return
        self.screen.store(guild.id, ScreenFrame(data_url, time.monotonic(), message.channel.id))
        if not self.screen.should_comment(guild.id):
            return
        owner_id = next(iter(self.settings.screen_owner_ids), None)
        member = guild.get_member(owner_id) if owner_id else None
        if member is None and owner_id:
            try:
                member = await guild.fetch_member(owner_id)
            except discord.HTTPException:
                return
        if member is None:
            return
        in_voice = self.voice.is_active(guild)
        try:
            result = await self.conversation.respond(
                author=member, guild=guild, channel_id=message.channel.id,
                text="(live screenshot of my screen)", images=[data_url], record=False, voice_mode=in_voice,
                bot_user_id=self.user.id if self.user else None,
                extra_instruction=(
                    f"This is a live snapshot of {member.display_name}'s screen; you're watching their screenshare. "
                    "React like a friend watching along: one short line about something specific and notable "
                    "(what they're doing, a mistake, something funny, a tip). Don't describe the whole screen. "
                    "If nothing interesting changed or there's nothing worth saying, reply with exactly SKIP."
                ),
            )
        except AIError as exc:
            log.info("Screen comment failed: %s", exc)
            return
        reply = result.text.strip()
        if not reply or reply.upper().strip(" .!*") == "SKIP" or reply == "…":
            return
        channel = message.channel
        await self.conversation.record_assistant(result.scope, guild, channel.id, result.personality.name, reply, in_voice)
        try:
            await channel.send(split_message(reply)[0], allowed_mentions=SAFE_MENTIONS)
        except discord.HTTPException:
            pass
        if in_voice:
            gs = await self.store.guild_settings(guild.id)
            try:
                await self.voice.speak(guild, reply, voice_id=gs.get("voice_id") or result.personality.voice_id)
            except VoiceError:
                pass

    # ------------------------------------------------------------- media
    def media_unavailable(self, kind: str) -> str | None:
        if kind == "voice":
            if self.voice.tts is None:
                return "Voice isn't set up (ELEVENLABS_API_KEY / ELEVENLABS_VOICE_ID)."
            if self.voice.ffmpeg is None:
                return "FFmpeg isn't installed, so I can't make voice messages."
            return None
        if self.media is None:
            return "Songs and sound effects need ELEVENLABS_API_KEY (and MEDIA_ENABLED=true)."
        return None

    def media_cooldown_left(self, user_id: int, kind: str) -> float:
        if kind == "voice" or self.settings.media_cooldown_seconds <= 0 or self.is_owner_id(user_id):
            return 0.0
        left = self._media_last.get(user_id, 0.0) + self.settings.media_cooldown_seconds - time.monotonic()
        return max(0.0, left)

    async def make_voice_message(self, *, author, guild, channel_id: int, text: str, message_id: int | None):
        """Generate Seris's reply and turn it into a voice-message clip. Returns (clip, reply_text)."""
        result = await self.conversation.respond(
            author=author, guild=guild, channel_id=channel_id, text=text, source="voice", voice_mode=True,
            bot_user_id=self.user.id if self.user else None, message_id=message_id,
            extra_instruction="Your reply will be sent as a Discord voice message in your voice. Just say it "
            "naturally (no markdown, emoji or stage directions). If they asked you to say something specific, say it.",
        )
        gs = await self.store.guild_settings(guild.id if guild else None)
        voice_id = gs.get("voice_id") or result.personality.voice_id
        from bot.tts import clean_for_speech, limit_text

        spoken, _ = limit_text(clean_for_speech(result.text), self.settings.tts_max_chars)
        mp3 = temp_path(self.settings.temp_audio_dir, "mp3")
        try:
            assert self.voice.tts is not None
            await self.voice.tts.synthesize(spoken or "…", mp3, voice_id)
            clip = await make_voice_clip(self.voice.ffmpeg or "ffmpeg", mp3)
        finally:
            mp3.unlink(missing_ok=True)
        return clip, result.text

    async def make_creation(self, kind: str, *, author, guild, channel_id: int, text: str, message_id: int | None):
        """Make a song or sound effect. Returns (path, caption). Caller deletes the file."""
        assert self.media is not None
        self._media_last[author.id] = time.monotonic()
        out = temp_path(self.settings.temp_audio_dir, "mp3")
        if kind == "song":
            seconds = requested_seconds(text, self.settings.music_default_seconds, 10, self.settings.music_max_seconds)
            await self.media.song(text, seconds, out)
            what = f"a {seconds}-second song"
        else:
            seconds = requested_seconds(text, 0, 1, 22) or None
            await self.media.sound_effect(text, seconds, out)
            what = "a sound effect"
        try:
            result = await self.conversation.respond(
                author=author, guild=guild, channel_id=channel_id, text=text,
                bot_user_id=self.user.id if self.user else None, message_id=message_id,
                extra_instruction=f"You just made them {what} based on their request; it's attached to your reply. "
                "Write a short in-character caption (1-2 lines). Don't write out lyrics or describe it at length.",
            )
            caption = result.text
        except AIError:
            caption = "🎵 here." if kind == "song" else "🔊 here."
        return out, caption

    async def _handle_media_message(self, message: discord.Message, kind: str, text: str) -> None:
        reason = self.media_unavailable(kind)
        if reason:
            await self._safe_reply(message, f"*{reason}*")
            return
        wait = self.media_cooldown_left(message.author.id, kind)
        if wait:
            await self._safe_reply(message, f"*give me {wait:.0f}s, still recovering from the last one*")
            return
        try:
            async with message.channel.typing():
                if kind == "voice":
                    clip, _ = await self.make_voice_message(
                        author=message.author, guild=message.guild, channel_id=message.channel.id,
                        text=text, message_id=message.id,
                    )
                    await send_voice_message(self, message.channel.id, clip, reply_to=message.id)
                    return
                try:
                    await message.add_reaction("🎵" if kind == "song" else "🔊")
                except discord.HTTPException:
                    pass
                path, caption = await self.make_creation(
                    kind, author=message.author, guild=message.guild, channel_id=message.channel.id,
                    text=text, message_id=message.id,
                )
            try:
                name = "seris-song.mp3" if kind == "song" else "seris-sfx.mp3"
                await message.reply(
                    split_message(caption)[0], file=discord.File(path, filename=name),
                    mention_author=False, allowed_mentions=SAFE_MENTIONS,
                )
            finally:
                path.unlink(missing_ok=True)
        except (MediaError, AIError) as exc:
            await self._safe_reply(message, f"*{exc}*")
        except discord.HTTPException as exc:
            log.warning("Couldn't send media: %s", exc)
            await self._safe_reply(message, "*Couldn't upload that (it may be too large for this server).*")
        except Exception:
            log.exception("Media generation failed")
            await self._safe_reply(message, "*Something went wrong making that.*")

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
