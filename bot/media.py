"""Voice messages, songs and sound effects.

* **Voice messages**: a real Discord voice message (the playable waveform
  bubble), not just an audio file. Speech comes from the normal ElevenLabs TTS,
  is converted to Ogg/Opus with FFmpeg, and is sent with the voice-message flag,
  a duration and a waveform. discord.py can't send voice messages itself, so the
  request is made directly through its HTTP client.
* **Songs**: ElevenLabs Music (``POST /v1/music``).
* **Sound effects**: ElevenLabs Sound Effects (``POST /v1/sound-generation``).

Everything uses the existing ELEVENLABS_API_KEY. Music and sound effects need an
ElevenLabs plan that includes them; errors are reported in chat.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import struct
import uuid
from dataclasses import dataclass
from pathlib import Path

import aiohttp
import discord
from discord.http import Route

log = logging.getLogger(__name__)

API_ROOT = "https://api.elevenlabs.io/v1"
VOICE_MESSAGE_FLAG = 1 << 13


class MediaError(Exception):
    """A user-presentable media generation failure."""


# ---------------------------------------------------------------- intent detection
_SONG_RE = re.compile(
    r"\b(make|write|sing|compose|create|generate|produce|drop|cook up|do)\b.{0,60}?"
    r"\b(song|track|beat|tune|music|jingle|rap|anthem|ballad|lullaby|instrumental|melody)\b"
    r"|\bsing\b.{0,20}\b(me|us|something|a|about)\b",
    re.IGNORECASE | re.DOTALL,
)
_SFX_RE = re.compile(r"\b(sound effect|sfx|sound of)\b", re.IGNORECASE)
_VOICE_MSG_RE = re.compile(
    r"\b(voice ?message|voice ?note|voice ?memo|vm|send (me |us )?(a |your )?voice|"
    r"in your voice|let me hear (you|your voice)|say (it|that|this) out loud|record yourself)\b",
    re.IGNORECASE,
)
_DURATION_RE = re.compile(r"(\d{1,3})\s*(seconds?|secs?|s|minutes?|mins?|m)\b", re.IGNORECASE)


def detect_media_request(text: str) -> str | None:
    """Return 'song', 'sfx', 'voice' or None for a chat message."""
    if _SONG_RE.search(text):
        return "song"
    if _SFX_RE.search(text) and re.search(r"\b(make|create|generate|do|give|play)\b", text, re.IGNORECASE):
        return "sfx"
    if _VOICE_MSG_RE.search(text):
        return "voice"
    return None


def requested_seconds(text: str, default: int, minimum: int, maximum: int) -> int:
    m = _DURATION_RE.search(text)
    if not m:
        return default
    value = int(m.group(1))
    if m.group(2).lower().startswith("m"):
        value *= 60
    return max(minimum, min(maximum, value))


# ---------------------------------------------------------------- ElevenLabs media
class ElevenLabsMedia:
    def __init__(self, api_key: str, timeout: float = 240.0) -> None:
        self._api_key = api_key
        self._timeout = timeout
        self._session: aiohttp.ClientSession | None = None

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._timeout, connect=15),
                headers={"xi-api-key": self._api_key, "User-Agent": "seris-discord-bot/1.0"},
            )
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def _post_audio(self, url: str, body: dict, out_path: Path, what: str) -> Path:
        session = await self._get_session()
        try:
            async with session.post(url, json=body, params={"output_format": "mp3_44100_128"}) as resp:
                if resp.status == 200:
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(out_path, "wb") as fh:
                        async for chunk in resp.content.iter_chunked(65536):
                            fh.write(chunk)
                    if out_path.stat().st_size == 0:
                        raise MediaError(f"ElevenLabs returned an empty {what}.")
                    return out_path
                detail = await resp.text()
        except asyncio.TimeoutError as exc:
            raise MediaError(f"Making the {what} took too long. Try a shorter one.") from exc
        except aiohttp.ClientError as exc:
            raise MediaError("Couldn't reach ElevenLabs.") from exc
        raise MediaError(_explain_error(resp.status, detail, what))

    async def song(self, prompt: str, seconds: int, out_path: Path) -> Path:
        body = {"prompt": prompt[:2000], "music_length_ms": seconds * 1000, "model_id": "music_v1"}
        return await self._post_audio(f"{API_ROOT}/music", body, out_path, "song")

    async def sound_effect(self, prompt: str, seconds: float | None, out_path: Path) -> Path:
        body: dict = {"text": prompt[:1000], "prompt_influence": 0.5}
        if seconds:
            body["duration_seconds"] = max(0.5, min(22.0, float(seconds)))
        return await self._post_audio(f"{API_ROOT}/sound-generation", body, out_path, "sound effect")


def _explain_error(status: int, detail: str, what: str) -> str:
    message = ""
    try:
        data = json.loads(detail)
        d = data.get("detail", data)
        if isinstance(d, dict):
            message = str(d.get("message") or d.get("status") or "")
            suggestion = (d.get("data") or {}).get("prompt_suggestion") if isinstance(d.get("data"), dict) else None
            if suggestion:
                message += f" Try something like: \"{suggestion[:300]}\""
        elif isinstance(d, str):
            message = d
    except ValueError:
        message = detail[:200]
    log.warning("ElevenLabs %s failed: HTTP %s %s", what, status, message[:300])
    if status == 401:
        return "ElevenLabs rejected the API key (check its permissions for music/sound effects)."
    if status in (402, 403) or "subscription" in message.lower() or "plan" in message.lower():
        return f"Your ElevenLabs plan doesn't include {what}s (or is out of credits)."
    if status == 429:
        return "ElevenLabs is rate-limiting right now. Try again in a minute."
    if status in (400, 422) and message:
        return f"ElevenLabs couldn't make that {what}: {message[:400]}"
    return f"ElevenLabs couldn't make the {what} (HTTP {status})."


# ---------------------------------------------------------------- voice messages
@dataclass
class VoiceClip:
    ogg: bytes
    duration: float
    waveform_b64: str


async def _run_ffmpeg(ffmpeg: str, *args: str, stdin: bytes | None = None) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-loglevel", "error", *args,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=120)
    if proc.returncode != 0:
        raise MediaError(f"Audio conversion failed: {err.decode(errors='ignore')[:200]}")
    return out


def compute_waveform(pcm_s16_mono: bytes, buckets: int = 256) -> bytes:
    """Discord voice-message waveform: up to 256 amplitude bytes (0-255)."""
    count = len(pcm_s16_mono) // 2
    if count == 0:
        return bytes([0] * 8)
    samples = struct.unpack(f"<{count}h", pcm_s16_mono[: count * 2])
    buckets = max(1, min(buckets, count))
    size = count / buckets
    peaks = []
    for i in range(buckets):
        chunk = samples[int(i * size): int((i + 1) * size)] or (0,)
        peaks.append(max(abs(s) for s in chunk))
    top = max(peaks) or 1
    return bytes(min(255, int(p / top * 255)) for p in peaks)


async def make_voice_clip(ffmpeg: str, audio_path: Path) -> VoiceClip:
    ogg = await _run_ffmpeg(
        ffmpeg, "-i", str(audio_path), "-vn", "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "64k",
        "-application", "voip", "-f", "ogg", "pipe:1",
    )
    pcm = await _run_ffmpeg(ffmpeg, "-i", str(audio_path), "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1")
    duration = round(len(pcm) / 2 / 8000, 2)
    waveform = await asyncio.to_thread(compute_waveform, pcm)  # CPU work off the event loop
    return VoiceClip(ogg=ogg, duration=max(duration, 0.1), waveform_b64=base64.b64encode(waveform).decode())


async def send_voice_message(
    client: discord.Client, channel_id: int, clip: VoiceClip, reply_to: int | None = None
) -> None:
    """Send a native Discord voice message (no text content is allowed with these)."""
    payload: dict = {
        "flags": VOICE_MESSAGE_FLAG,
        "attachments": [
            {
                "id": 0,
                "filename": "voice-message.ogg",
                "duration_secs": clip.duration,
                "waveform": clip.waveform_b64,
            }
        ],
        "allowed_mentions": {"parse": [], "replied_user": False},
    }
    if reply_to:
        payload["message_reference"] = {"message_id": reply_to, "fail_if_not_exists": False}
    file = discord.File(io.BytesIO(clip.ogg), filename="voice-message.ogg")
    form = [
        {"name": "payload_json", "value": json.dumps(payload)},
        {"name": "files[0]", "value": file.fp, "filename": "voice-message.ogg", "content_type": "audio/ogg"},
    ]
    try:
        await client.http.request(
            Route("POST", "/channels/{channel_id}/messages", channel_id=channel_id), files=[file], form=form
        )
    finally:
        file.close()


def temp_path(directory: Path, suffix: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"seris-{uuid.uuid4().hex}.{suffix}"
