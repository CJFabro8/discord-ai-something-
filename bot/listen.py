"""Voice listening: Seris hears specific users in a voice channel and answers out loud.

How it works:
1. Seris joins with ``discord-ext-voice-recv``'s ``VoiceRecvClient`` (not
   deafened), so Discord sends her the channel's audio.
2. ``ListenSink`` receives Opus packets on a background thread, keeps only the
   allowed user(s) (``LISTEN_USER_IDS``), removes Discord's DAVE end-to-end
   encryption with discord.py's own DAVE session, and decodes to PCM.
3. A simple voice-activity detector (loudness + silence timing) cuts the
   audio into utterances: when you stop talking for ``LISTEN_SILENCE_SECONDS``,
   the utterance is finished.
4. The clip is converted to 16 kHz mono WAV and transcribed (ElevenLabs
   Scribe by default), then handed to the normal conversation pipeline. The
   reply is posted in the linked text channel and spoken in voice.

Listening is optional: if the receive library or speech-to-text isn't
available, Seris still joins and speaks normally.
"""

from __future__ import annotations

import asyncio
import io
import logging
import threading
import time
import wave
from dataclasses import dataclass, field
from typing import Awaitable, Callable

import discord

try:  # optional dependency
    from discord.ext import voice_recv
    from discord.ext.voice_recv.rtp import OPUS_SILENCE

    HAS_VOICE_RECV = True
except Exception:  # pragma: no cover - depends on install
    voice_recv = None  # type: ignore[assignment]
    OPUS_SILENCE = b"\xf8\xff\xfe"
    HAS_VOICE_RECV = False

try:
    import audioop  # stdlib on <=3.12, provided by audioop-lts on 3.13+
except ImportError:  # pragma: no cover
    audioop = None  # type: ignore[assignment]

try:
    import davey  # type: ignore

    HAS_DAVEY = True
except ImportError:  # pragma: no cover
    davey = None  # type: ignore[assignment]
    HAS_DAVEY = False

from bot.stt import STTError, STTProvider
from bot.tasks import spawn

log = logging.getLogger(__name__)

SAMPLE_RATE = 48000
CHANNELS = 2
SAMPLE_WIDTH = 2
FRAME_SECONDS = 0.02  # Discord sends 20 ms Opus frames

TranscriptHandler = Callable[[discord.Guild, discord.Member, str], Awaitable[None]]


def pcm_to_wav_16k_mono(pcm: bytes) -> bytes:
    """48 kHz stereo s16le PCM -> 16 kHz mono WAV (smaller upload, ideal for speech recognition)."""
    if audioop is None:
        mono, rate = pcm, SAMPLE_RATE
        channels = CHANNELS
    else:
        mono = audioop.tomono(pcm, SAMPLE_WIDTH, 0.5, 0.5)
        mono, _ = audioop.ratecv(mono, SAMPLE_WIDTH, 1, SAMPLE_RATE, 16000, None)
        rate, channels = 16000, 1
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(SAMPLE_WIDTH)
        w.setframerate(rate)
        w.writeframes(mono)
    return buf.getvalue()


def frame_loudness(pcm: bytes) -> int:
    if audioop is None or not pcm:
        return 1000 if pcm else 0
    return audioop.rms(pcm, SAMPLE_WIDTH)


@dataclass
class Utterance:
    chunks: list[bytes] = field(default_factory=list)
    voiced_frames: int = 0
    total_frames: int = 0
    started: float = 0.0
    last_voice: float = 0.0

    @property
    def duration(self) -> float:
        return self.total_frames * FRAME_SECONDS

    @property
    def voiced_seconds(self) -> float:
        return self.voiced_frames * FRAME_SECONDS


class UtteranceCollector:
    """Thread-safe per-user audio buffers with silence-based end-of-speech detection."""

    def __init__(self, *, silence_seconds: float, min_speech_seconds: float, max_seconds: float, threshold: int) -> None:
        self.silence_seconds = silence_seconds
        self.min_speech_seconds = min_speech_seconds
        self.max_seconds = max_seconds
        self.threshold = threshold
        self._lock = threading.Lock()
        self._buffers: dict[int, Utterance] = {}

    def add(self, user_id: int, pcm: bytes, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        voiced = frame_loudness(pcm) >= self.threshold
        with self._lock:
            utt = self._buffers.get(user_id)
            if utt is None:
                if not voiced:
                    return  # don't start an utterance on background noise
                utt = self._buffers[user_id] = Utterance(started=now, last_voice=now)
            utt.chunks.append(pcm)
            utt.total_frames += 1
            if voiced:
                utt.voiced_frames += 1
                utt.last_voice = now

    def pop_finished(self, now: float | None = None) -> list[tuple[int, bytes]]:
        """Return (user_id, pcm) for utterances that have ended; discard ones too short to be speech."""
        now = time.monotonic() if now is None else now
        done: list[tuple[int, bytes]] = []
        with self._lock:
            for user_id, utt in list(self._buffers.items()):
                silent_for = now - utt.last_voice
                if utt.duration >= self.max_seconds or silent_for >= self.silence_seconds:
                    del self._buffers[user_id]
                    if utt.voiced_seconds >= self.min_speech_seconds:
                        done.append((user_id, b"".join(utt.chunks)))
        return done

    def clear(self) -> None:
        with self._lock:
            self._buffers.clear()

    def discard_all(self) -> bool:
        """Drop any audio collected so far. Returns True if real speech was discarded."""
        with self._lock:
            had_speech = any(u.voiced_seconds >= self.min_speech_seconds for u in self._buffers.values())
            self._buffers.clear()
        return had_speech


if HAS_VOICE_RECV:

    class ListenSink(voice_recv.AudioSink):  # type: ignore[misc]
        """Receives raw Opus, keeps allowed users only, undoes DAVE E2EE, decodes to PCM."""

        def __init__(self, allowed_user_ids: frozenset[int], collector: UtteranceCollector) -> None:
            super().__init__()
            self.allowed = allowed_user_ids
            self.collector = collector
            self._decoders: dict[int, discord.opus.Decoder] = {}
            self._errors = 0
            self._announced: set[int] = set()
            self.stats: dict[str, int] = dict.fromkeys(
                ("packets", "unknown_user", "other_users", "silence", "yours", "plain_frames", "dave_frames", "dave_ok",
                 "dave_no_session", "dave_failed", "decode_failed", "decoded", "loud"), 0
            )

        def wants_opus(self) -> bool:
            return True  # we decrypt (DAVE) before decoding, so take the raw packets

        def write(self, user, data) -> None:  # runs on the receive thread
            stats = self.stats
            stats["packets"] += 1
            packet = getattr(data, "packet", None)
            user_id = getattr(user, "id", None)
            if user_id is None and packet is not None:
                # Member not resolved yet (e.g. not in cache): map the RTP stream ID ourselves.
                vc = self.voice_client
                getter = getattr(vc, "_get_id_from_ssrc", None)
                user_id = getter(getattr(packet, "ssrc", None)) if getter else None
            if user_id is None:
                stats["unknown_user"] += 1
                return
            if user_id not in self.allowed:
                stats["other_users"] += 1
                return
            opus = getattr(data, "opus", None)
            if not packet or not opus or opus == OPUS_SILENCE:
                stats["silence"] += 1
                return
            stats["yours"] += 1
            try:
                decrypted = self._dave_decrypt(user_id, opus)
                if decrypted is None:
                    return  # counted in _dave_decrypt
                decoder = self._decoders.get(user_id)
                if decoder is None:
                    decoder = self._decoders[user_id] = discord.opus.Decoder()
                pcm = decoder.decode(decrypted, fec=False)
            except Exception as exc:
                stats["decode_failed"] += 1
                self._errors += 1
                if self._errors in (1, 50, 500):
                    log.warning("Couldn't decode received voice audio (%s errors so far): %s", self._errors, exc)
                return
            stats["decoded"] += 1
            if frame_loudness(pcm) >= self.collector.threshold:
                stats["loud"] += 1
            if user_id not in self._announced:
                self._announced.add(user_id)
                log.info("Receiving mic audio from user %s (frame %d bytes, %s, DAVE %s)", user_id, len(opus),
                         "E2EE" if _is_dave_frame(opus) else "plain", self.dave_status())
            self.collector.add(user_id, pcm)

        def _session(self):
            return getattr(getattr(self.voice_client, "_connection", None), "dave_session", None)

        def dave_status(self) -> str:
            state = getattr(self.voice_client, "_connection", None)
            session = self._session()
            version = getattr(state, "dave_protocol_version", "?")
            if session is None:
                return f"protocol={version} session=none"
            return f"protocol={version} ready={getattr(session, 'ready', '?')} status={getattr(session, 'status', '?')}"

        def _dave_decrypt(self, user_id: int, opus: bytes) -> bytes | None:
            """Undo DAVE end-to-end encryption if this frame is encrypted (decided per frame)."""
            if not _is_dave_frame(opus):
                self.stats["plain_frames"] += 1
                return opus  # ordinary Opus (call isn't E2EE, or a passthrough frame)
            self.stats["dave_frames"] += 1
            session = self._session()
            if session is None or not HAS_DAVEY:
                self.stats["dave_no_session"] += 1
                if self.stats["dave_no_session"] in (1, 200):
                    log.warning("Got E2EE (DAVE) audio but there's no DAVE session (%s)", self.dave_status())
                return None
            try:
                out = session.decrypt(user_id, davey.MediaType.audio, opus)
            except Exception as exc:
                self.stats["dave_failed"] += 1
                if self.stats["dave_failed"] in (1, 100, 1000):
                    detail = ""
                    try:
                        st = session.get_decryption_stats(user_id)
                        if st is not None:
                            detail = f" missing_keys={st.missing_keys} invalid_nonces={st.invalid_nonces} passthroughs={st.passthroughs}"
                    except Exception:
                        pass
                    log.warning("DAVE decryption failed for user %s (%s%s): %r", user_id, self.dave_status(), detail, exc)
                return None
            out = bytes(out) if out is not None else None
            if out:
                self.stats["dave_ok"] += 1
            return out or None

        def cleanup(self) -> None:
            self._decoders.clear()


def _is_dave_frame(opus: bytes) -> bool:
    # DAVE end-to-end-encrypted frames end with the 0xFAFA magic marker; plain Opus frames don't.
    return len(opus) > 12 and opus.endswith(b"\xfa\xfa")


_UNLOCKED = asyncio.Lock()


class VoiceListener:
    """Owns per-guild listening sessions and turns finished utterances into transcripts."""

    def __init__(
        self,
        stt: STTProvider | None,
        allowed_user_ids: frozenset[int],
        *,
        enabled: bool = True,
        silence_seconds: float = 1.0,
        min_speech_seconds: float = 0.5,
        max_seconds: float = 25.0,
        threshold: int = 350,
        require_name: bool = False,
        names: tuple[str, ...] = ("seris",),
    ) -> None:
        self.stt = stt
        self.allowed = allowed_user_ids
        self.enabled = enabled
        self.require_name = require_name  # default for everyone
        self.name_required_for: dict[int, bool] = {}  # per-user override (set with "wake word on/off")
        self.names = tuple(n.lower() for n in names)
        self._collector_args = dict(
            silence_seconds=silence_seconds, min_speech_seconds=min_speech_seconds, max_seconds=max_seconds, threshold=threshold
        )
        self._sessions: dict[int, tuple[UtteranceCollector, asyncio.Task]] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self.on_transcript: TranscriptHandler | None = None
        # Set by the bot: returns True while Seris is replying/talking (or just finished) in a guild.
        self.is_busy: Callable[[int], bool] = lambda guild_id: False

    @property
    def available(self) -> bool:
        return self.unavailable_reason() is None

    def unavailable_reason(self) -> str | None:
        if not self.enabled:
            return "listening is turned off (LISTEN_ENABLED=false)"
        if not HAS_VOICE_RECV:
            return "discord-ext-voice-recv is not installed"
        if self.stt is None:
            return "no speech-to-text provider (needs ELEVENLABS_API_KEY)"
        if not self.allowed:
            return "LISTEN_USER_IDS is empty"
        if not _try_load_opus():
            return "the Opus audio library (libopus) isn't installed on the host"
        return None

    def connect_class(self):
        return voice_recv.VoiceRecvClient if self.available else discord.VoiceClient

    def attach(self, guild: discord.Guild, vc: discord.VoiceClient) -> bool:
        """Start listening on a fresh connection. Returns True if listening started."""
        if not self.available:
            log.warning("Not listening in guild %s: %s", guild.id, self.unavailable_reason())
            return False
        if not isinstance(vc, voice_recv.VoiceRecvClient):
            log.warning("Not listening in guild %s: connected with a non-receiving voice client (%s)", guild.id, type(vc).__name__)
            return False
        self.detach(guild.id, vc)
        collector = UtteranceCollector(**self._collector_args)
        sink = ListenSink(self.allowed, collector)
        try:
            vc.listen(sink)
        except Exception:
            log.exception("Couldn't start listening in guild %s", guild.id)
            return False
        task = asyncio.create_task(self._watch(guild, collector, sink))
        self._sessions[guild.id] = (collector, task)
        log.info("Listening for %d user(s) in guild %s", len(self.allowed), guild.id)
        return True

    def detach(self, guild_id: int, vc: discord.VoiceClient | None = None) -> None:
        session = self._sessions.pop(guild_id, None)
        if session:
            session[0].clear()
            session[1].cancel()
        if vc is not None and HAS_VOICE_RECV and isinstance(vc, voice_recv.VoiceRecvClient):
            try:
                if vc.is_listening():
                    vc.stop_listening()
            except Exception:
                pass

    def is_listening(self, guild_id: int) -> bool:
        return guild_id in self._sessions

    async def _watch(self, guild: discord.Guild, collector: UtteranceCollector, sink=None) -> None:
        last_report = time.monotonic()
        last_stats: dict[str, int] = {}
        while True:
            await asyncio.sleep(0.15)
            if self.is_busy(guild.id) or self._locks.get(guild.id, _UNLOCKED).locked():
                # Let her finish: anything said while she's thinking/talking (or right after) is dropped,
                # instead of piling up replies.
                if collector.discard_all():
                    log.info("Ignored speech in guild %s: still replying/talking", guild.id)
                continue
            for user_id, pcm in collector.pop_finished():
                spawn(self._handle(guild, user_id, pcm), name="voice-utterance")
            now = time.monotonic()
            if sink is not None and now - last_report >= 10:
                last_report = now
                stats = dict(sink.stats)
                if stats != last_stats:
                    last_stats = stats
                    log.info(
                        "Voice receive (guild %s): packets=%d yours=%d decoded=%d loud=%d | plain=%d e2ee=%d "
                        "e2ee_ok=%d e2ee_failed=%d no_session=%d decode_failed=%d | other_users=%d unknown_user=%d "
                        "silence=%d | DAVE %s",
                        guild.id, stats["packets"], stats["yours"], stats["decoded"], stats["loud"],
                        stats["plain_frames"], stats["dave_frames"], stats["dave_ok"], stats["dave_failed"],
                        stats["dave_no_session"], stats["decode_failed"], stats["other_users"],
                        stats["unknown_user"], stats["silence"], sink.dave_status(),
                    )

    async def _handle(self, guild: discord.Guild, user_id: int, pcm: bytes) -> None:
        lock = self._locks.setdefault(guild.id, asyncio.Lock())
        async with lock:  # one utterance at a time per server, in order
            try:
                assert self.stt is not None
                wav = await asyncio.to_thread(pcm_to_wav_16k_mono, pcm)
                text = await self.stt.transcribe(wav)
            except STTError as exc:
                log.warning("Speech-to-text failed: %s", exc)
                return
            except Exception:
                log.exception("Speech-to-text crashed")
                return
            text = text.strip()
            log.info("Transcribed %.1fs of speech from %s: %d chars", len(pcm) / (SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH), user_id, len(text))
            if not self.accept(text, user_id):
                log.info("Ignored transcript (empty, noise, or name not said)")
                return
            member = guild.get_member(user_id)
            if member is None:
                try:
                    member = await guild.fetch_member(user_id)
                except Exception:
                    log.warning("Heard user %s but couldn't look them up in the server", user_id)
                    return
            if self.on_transcript is None:
                return
            log.info("Heard %s in guild %s (%d chars)", user_id, guild.id, len(text))
            try:
                await self.on_transcript(guild, member, text)
            except Exception:
                log.exception("Failed to answer a voice message")

    def needs_name(self, user_id: int | None) -> bool:
        if user_id is not None and user_id in self.name_required_for:
            return self.name_required_for[user_id]
        return self.require_name

    def accept(self, text: str, user_id: int | None = None) -> bool:
        cleaned = text.strip(" .,!?…-").lower()
        if len(cleaned) < 2:
            return False
        if cleaned in {"you", "thank you", "thanks for watching", "bye", "uh", "um", "hmm"}:
            return False  # common transcription noise from tiny clips
        if self.needs_name(user_id) and not any(n in cleaned for n in self.names):
            return False
        return True

    async def close(self) -> None:
        for gid in list(self._sessions):
            self.detach(gid)
        if self.stt:
            await self.stt.close()


def _try_load_opus() -> bool:
    if discord.opus.is_loaded():
        return True
    try:
        return bool(discord.opus._load_default())
    except Exception:
        return False
