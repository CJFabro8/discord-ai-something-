"""Discord voice-channel playback for Seris.

Seris really joins the voice channel (discord.py voice + PyNaCl + DAVE
end-to-end encryption via ``davey``) and plays generated speech through
FFmpeg. ``FFmpegOpusAudio`` lets FFmpeg do the Opus encoding, so no separate
libopus install is needed in Python.

Long replies are split into sentence-sized chunks; the next chunk is
synthesised while the current one plays, so speech starts quickly. Temporary
audio files are deleted as soon as they've played (and on startup).
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import discord

from bot.tts import TTSError, TTSProvider, chunk_text, clean_for_speech, limit_text
from bot.tasks import spawn

log = logging.getLogger(__name__)


class VoiceError(Exception):
    """A user-presentable voice failure."""


def find_ffmpeg() -> str | None:
    return os.environ.get("FFMPEG_PATH") or shutil.which("ffmpeg")


@dataclass
class SpeechJob:
    text: str
    voice_id: str | None
    model: str | None = None
    done: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())


@dataclass
class GuildVoiceState:
    guild_id: int
    text_channel_id: int | None
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=40))
    worker: asyncio.Task | None = None
    last_activity: float = field(default_factory=time.monotonic)
    alone_since: float | None = None
    speaking: bool = False
    finished_at: float = 0.0
    replying: int = 0  # replies being generated right now (before/while speech is queued)


class VoiceManager:
    def __init__(
        self,
        client: discord.Client,
        tts: TTSProvider | None,
        temp_dir: Path,
        *,
        max_concurrency: int = 1,
        max_chars: int = 1200,
        chunk_chars: int = 400,
        idle_timeout: int = 300,
        listener=None,
    ) -> None:
        self.client = client
        self.listener = listener
        self.tts = tts
        self.temp_dir = temp_dir
        self.max_chars = max_chars
        self.chunk_chars = chunk_chars
        self.idle_timeout = idle_timeout
        self.ffmpeg = find_ffmpeg()
        self._tts_semaphore = asyncio.Semaphore(max_concurrency)
        self._states: dict[int, GuildVoiceState] = {}
        self._join_locks: dict[int, asyncio.Lock] = {}
        self._idle_task: asyncio.Task | None = None

    # ----------------------------------------------------------------- setup
    def start(self) -> None:
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.cleanup_temp_files(max_age=0)
        if self._idle_task is None:
            self._idle_task = asyncio.create_task(self._idle_loop())

    def cleanup_temp_files(self, max_age: float = 600) -> int:
        removed = 0
        now = time.time()
        if not self.temp_dir.exists():
            return 0
        for path in self.temp_dir.glob("seris-*"):
            try:
                if now - path.stat().st_mtime >= max_age:
                    path.unlink()
                    removed += 1
            except OSError:
                pass
        return removed

    @property
    def available(self) -> bool:
        return self.tts is not None and self.ffmpeg is not None

    def unavailable_reason(self) -> str | None:
        if self.tts is None:
            return "Voice isn't configured: the bot owner needs to set ELEVENLABS_API_KEY and ELEVENLABS_VOICE_ID."
        if self.ffmpeg is None:
            return "FFmpeg isn't installed on the host, so I can't play audio. See README → Troubleshooting."
        return None

    # ------------------------------------------------------------ connection
    def voice_client(self, guild: discord.Guild) -> discord.VoiceClient | None:
        vc = guild.voice_client
        return vc if isinstance(vc, discord.VoiceClient) and vc.is_connected() else None

    def linked_text_channel(self, guild_id: int) -> int | None:
        state = self._states.get(guild_id)
        return state.text_channel_id if state else None

    def is_active(self, guild: discord.Guild | None) -> bool:
        return guild is not None and self.voice_client(guild) is not None

    async def join(self, channel: discord.VoiceChannel | discord.StageChannel, text_channel_id: int | None) -> discord.VoiceClient:
        reason = self.unavailable_reason()
        if reason:
            raise VoiceError(reason)
        guild = channel.guild
        me = guild.me
        perms = channel.permissions_for(me)
        if not perms.connect:
            raise VoiceError(f"I don't have permission to connect to {channel.mention}.")
        if not perms.speak:
            raise VoiceError(f"I don't have permission to speak in {channel.mention}.")
        lock = self._join_locks.setdefault(guild.id, asyncio.Lock())
        async with lock:
            vc = self.voice_client(guild)
            try:
                if vc is not None:
                    if vc.channel.id != channel.id:
                        await vc.move_to(channel)
                else:
                    stale = guild.voice_client
                    if stale is not None:  # half-open connection from an earlier failure
                        await stale.disconnect(force=True)
                    # Join undeafened and unmuted: undeafened so Discord sends us the channel's
                    # audio (needed for listening), unmuted so our speech is heard.
                    cls = self.listener.connect_class() if self.listener else discord.VoiceClient
                    vc = await channel.connect(timeout=20.0, reconnect=True, self_deaf=False, self_mute=False, cls=cls)
            except asyncio.TimeoutError as exc:
                raise VoiceError("Connecting to the voice channel timed out. Please try again.") from exc
            except discord.ClientException as exc:
                raise VoiceError(f"Couldn't join the voice channel: {exc}") from exc
            except discord.DiscordException as exc:
                log.exception("Voice connect failed")
                raise VoiceError("Discord refused the voice connection. Please try again in a moment.") from exc
            state = self._states.get(guild.id)
            if state is None:
                state = GuildVoiceState(guild_id=guild.id, text_channel_id=text_channel_id)
                self._states[guild.id] = state
            else:
                state.text_channel_id = text_channel_id or state.text_channel_id
            state.last_activity = time.monotonic()
            state.alone_since = None
            if state.worker is None or state.worker.done():
                state.worker = asyncio.create_task(self._speech_worker(guild.id))
            await self._ensure_undeafened(guild, vc)
            if self.listener and not self.listener.is_listening(guild.id):
                self.listener.attach(guild, vc)
            log.info("Joined voice channel %s in guild %s", channel.id, guild.id)
            return vc

    @staticmethod
    async def _ensure_undeafened(guild: discord.Guild, vc: discord.VoiceClient) -> None:
        """Clear any leftover self-deaf/self-mute (e.g. from an older connection)."""
        me = guild.me
        voice = getattr(me, "voice", None)
        if voice and (voice.self_deaf or voice.self_mute):
            try:
                await guild.change_voice_state(channel=vc.channel, self_deaf=False, self_mute=False)
            except Exception:
                log.warning("Couldn't clear self-deaf/self-mute in guild %s", guild.id)

    async def leave(self, guild: discord.Guild) -> bool:
        state = self._states.pop(guild.id, None)
        vc = guild.voice_client
        if self.listener:
            self.listener.detach(guild.id, vc if isinstance(vc, discord.VoiceClient) else None)
        if state:
            self._drain(state, VoiceError("Left the voice channel."))
            if state.worker:
                state.worker.cancel()
        if vc is None:
            return state is not None
        try:
            if isinstance(vc, discord.VoiceClient) and (vc.is_playing() or vc.is_paused()):
                vc.stop()
            await vc.disconnect(force=True)
        except Exception:  # pragma: no cover - best effort
            log.exception("Error while disconnecting from voice")
        log.info("Left voice in guild %s", guild.id)
        return True

    def handle_bot_voice_update(self, guild: discord.Guild, after_channel: discord.abc.Connectable | None) -> None:
        """Called on our own voice state change. Cleans up if we were kicked/disconnected."""
        if after_channel is None and guild.id in self._states:
            # discord.py retries transient drops itself; a None channel means we're really out.
            async def _confirm() -> None:
                await asyncio.sleep(5)
                if self.voice_client(guild) is None and guild.id in self._states:
                    log.info("Disconnected from voice in guild %s; cleaning up", guild.id)
                    if self.listener:
                        self.listener.detach(guild.id)
                    state = self._states.pop(guild.id)
                    self._drain(state, VoiceError("I was disconnected from voice."))
                    if state.worker:
                        state.worker.cancel()

            spawn(_confirm(), name="voice-disconnect-check")

    async def shutdown(self) -> None:
        if self._idle_task:
            self._idle_task.cancel()
        for guild in list(self.client.guilds):
            if guild.voice_client is not None:
                await self.leave(guild)
        self.cleanup_temp_files(max_age=0)
        if self.tts:
            await self.tts.close()
        if self.listener:
            await self.listener.close()

    # -------------------------------------------------------------- speaking
    async def speak(
        self, guild: discord.Guild, text: str, voice_id: str | None = None, wait: bool = False, model: str | None = None
    ) -> bool:
        """Queue text to be spoken. Returns True if the text was truncated for length."""
        state = self._states.get(guild.id)
        if state is None or self.voice_client(guild) is None:
            raise VoiceError("I'm not in a voice channel. Use /join first.")
        cleaned = clean_for_speech(text)
        if not cleaned:
            raise VoiceError("There's nothing speakable in that message.")
        cleaned, truncated = limit_text(cleaned, self.max_chars)
        job = SpeechJob(text=cleaned, voice_id=voice_id, model=model)
        try:
            state.queue.put_nowait(job)
        except asyncio.QueueFull as exc:
            raise VoiceError("I've got too much queued to say already — give me a second.") from exc
        state.last_activity = time.monotonic()
        if wait:
            await job.done
        return truncated

    def _job_finished(self, guild_id: int) -> None:
        state = self._states.get(guild_id)
        if state is not None and state.queue.empty():
            state.speaking = False
            state.finished_at = time.monotonic()

    def is_busy(self, guild_id: int, cooldown: float = 0.0) -> bool:
        """True while she's generating a reply, talking, has speech queued, or just finished (cooldown)."""
        state = self._states.get(guild_id)
        if state is None:
            return False
        if state.replying > 0 or state.speaking or not state.queue.empty():
            return True
        guild = self.client.get_guild(guild_id) if self.client else None
        vc = self.voice_client(guild) if guild else None
        if vc is not None and vc.is_playing():
            return True
        return cooldown > 0 and time.monotonic() - state.finished_at < cooldown

    def begin_reply(self, guild_id: int) -> None:
        state = self._states.get(guild_id)
        if state is not None:
            state.replying += 1

    def end_reply(self, guild_id: int) -> None:
        state = self._states.get(guild_id)
        if state is not None:
            state.replying = max(0, state.replying - 1)
            if state.replying == 0 and not state.speaking and state.queue.empty():
                state.finished_at = max(state.finished_at, time.monotonic())

    async def stop_speaking(self, guild: discord.Guild) -> None:
        state = self._states.get(guild.id)
        if state:
            self._drain(state, VoiceError("Stopped."))
        vc = self.voice_client(guild)
        if vc and vc.is_playing():
            vc.stop()

    @staticmethod
    def _drain(state: GuildVoiceState, exc: Exception) -> None:
        while not state.queue.empty():
            job: SpeechJob = state.queue.get_nowait()
            if not job.done.done():
                job.done.set_exception(exc)
                job.done.exception()  # mark retrieved

    async def _synthesize(self, text: str, voice_id: str | None, model: str | None = None) -> Path:
        assert self.tts is not None
        path = self.temp_dir / f"seris-{uuid.uuid4().hex}.{self.tts.file_extension}"
        async with self._tts_semaphore:
            try:
                return await self.tts.synthesize(text, path, voice_id, model)
            except BaseException:
                _unlink(path)
                raise

    async def _speech_worker(self, guild_id: int) -> None:
        while True:
            state = self._states.get(guild_id)
            if state is None:
                return
            job: SpeechJob = await state.queue.get()
            state.speaking = True
            try:
                await self._play_job(guild_id, job)
                if not job.done.done():
                    job.done.set_result(None)
            except asyncio.CancelledError:
                state.speaking = False
                if not job.done.done():
                    job.done.cancel()
                raise
            except Exception as exc:
                if isinstance(exc, (TTSError, VoiceError)):
                    log.warning("Speech failed in guild %s: %s", guild_id, exc)
                else:
                    log.exception("Unexpected speech failure in guild %s", guild_id)
                if not job.done.done():
                    job.done.set_exception(exc if isinstance(exc, (TTSError, VoiceError)) else VoiceError("Playback failed."))
                    job.done.exception()
                await self._report_failure(guild_id, exc)
            finally:
                self._job_finished(guild_id)

    async def _report_failure(self, guild_id: int, exc: Exception) -> None:
        state = self._states.get(guild_id)
        if not state or not state.text_channel_id:
            return
        channel = self.client.get_channel(state.text_channel_id)
        if isinstance(channel, discord.abc.Messageable):
            msg = str(exc) if isinstance(exc, (TTSError, VoiceError)) else "Something went wrong while speaking."
            try:
                await channel.send(f"🔇 {msg}", delete_after=30)
            except discord.HTTPException:
                pass

    async def _play_job(self, guild_id: int, job: SpeechJob) -> None:
        chunks = speech_chunks(job.text, self.chunk_chars)
        if not chunks:
            return
        next_task: asyncio.Task | None = asyncio.create_task(self._synthesize(chunks[0], job.voice_id, job.model))
        try:
            for i in range(len(chunks)):
                assert next_task is not None
                path = await next_task
                next_task = asyncio.create_task(self._synthesize(chunks[i + 1], job.voice_id, job.model)) if i + 1 < len(chunks) else None
                try:
                    await self._play_file(guild_id, path)
                finally:
                    _unlink(path)
        finally:
            if next_task is not None:
                next_task.cancel()
                try:
                    leftover = await next_task
                    _unlink(leftover)
                except BaseException:
                    pass

    async def _play_file(self, guild_id: int, path: Path) -> None:
        guild = self.client.get_guild(guild_id)
        vc = self.voice_client(guild) if guild else None
        if vc is None:
            # discord.py may be mid-reconnect; give it a moment before giving up.
            for _ in range(50):
                await asyncio.sleep(0.2)
                vc = self.voice_client(guild) if guild else None
                if vc is not None:
                    break
            else:
                raise VoiceError("I lost my voice connection.")
        # Never cut off audio that's still playing: wait for it to finish (bounded).
        waited = 0.0
        while vc.is_playing() or vc.is_paused():
            await asyncio.sleep(0.1)
            waited += 0.1
            if waited > 120:
                raise VoiceError("Previous audio never finished playing.")
        loop = asyncio.get_running_loop()
        finished = loop.create_future()

        def _after(error: Exception | None) -> None:
            def _set() -> None:
                if not finished.done():
                    finished.set_exception(error) if error else finished.set_result(None)

            loop.call_soon_threadsafe(_set)

        source = discord.FFmpegOpusAudio(str(path), executable=self.ffmpeg or "ffmpeg", options="-vn")
        try:
            vc.play(source, after=_after)
        except discord.ClientException as exc:
            source.cleanup()
            raise VoiceError(f"Couldn't play audio: {exc}") from exc
        try:
            await asyncio.wait_for(finished, timeout=300)
        except asyncio.TimeoutError:
            vc.stop()
        except Exception as exc:
            raise VoiceError(f"Audio playback error: {exc}") from exc
        state = self._states.get(guild_id)
        if state:
            state.last_activity = time.monotonic()

    # ------------------------------------------------------------ idle leave
    async def _idle_loop(self) -> None:
        while True:
            await asyncio.sleep(30)
            try:
                await self._check_idle()
                self.cleanup_temp_files(max_age=900)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Voice idle check failed")

    async def _check_idle(self) -> None:
        now = time.monotonic()
        for guild_id, state in list(self._states.items()):
            guild = self.client.get_guild(guild_id)
            vc = self.voice_client(guild) if guild else None
            if guild is None or vc is None:
                continue
            humans = [m for m in vc.channel.members if not m.bot]
            if humans:
                state.alone_since = None
                continue
            state.alone_since = state.alone_since or now
            # Leave after 60s alone, or after the configured idle timeout.
            if now - state.alone_since >= min(60, self.idle_timeout or 60):
                log.info("Leaving voice in guild %s: channel is empty", guild_id)
                await self.leave(guild)
        if self.idle_timeout:
            for guild_id, state in list(self._states.items()):
                guild = self.client.get_guild(guild_id)
                if guild and now - state.last_activity >= self.idle_timeout and state.queue.empty():
                    vc = self.voice_client(guild)
                    if vc and not vc.is_playing():
                        log.info("Leaving voice in guild %s after %ss idle", guild_id, self.idle_timeout)
                        await self.leave(guild)


def speech_chunks(text: str, chunk_chars: int, first_chars: int = 160) -> list[str]:
    """Split text for TTS with a short first chunk (speech starts sooner) and fuller later chunks."""
    small = chunk_text(text, min(first_chars, chunk_chars))
    if not small:
        return []
    chunks = [small[0]]
    current = ""
    for piece in small[1:]:
        if current and len(current) + 1 + len(piece) > chunk_chars:
            chunks.append(current)
            current = piece
        else:
            current = f"{current} {piece}".strip()
    if current:
        chunks.append(current)
    return chunks


def _unlink(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        log.warning("Couldn't delete temp audio file %s", path.name)
