"""Speech-to-text providers.

ElevenLabs "Scribe" is used by default because it reuses the ElevenLabs API key
Seris already has for text-to-speech, so no extra account is needed. To add
another provider, subclass :class:`STTProvider` and return it from
:func:`create_stt_provider`.
"""

from __future__ import annotations

import abc
import asyncio
import logging

import aiohttp

from bot.config import Settings

log = logging.getLogger(__name__)


class STTError(Exception):
    """A user-presentable speech-to-text failure."""


class STTProvider(abc.ABC):
    name = "base"

    @abc.abstractmethod
    async def transcribe(self, wav_bytes: bytes) -> str:
        """Return the text spoken in a 16-bit PCM WAV clip ('' if nothing intelligible)."""

    async def close(self) -> None:
        return None


class ElevenLabsSTT(STTProvider):
    name = "elevenlabs-scribe"
    API_URL = "https://api.elevenlabs.io/v1/speech-to-text"

    def __init__(self, api_key: str, model_id: str = "scribe_v1", language: str | None = None, timeout: float = 45.0) -> None:
        self._api_key = api_key
        self.model_id = model_id
        self.language = language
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

    async def transcribe(self, wav_bytes: bytes) -> str:
        for attempt in range(1, 3):
            form = aiohttp.FormData()
            form.add_field("model_id", self.model_id)
            form.add_field("tag_audio_events", "false")
            if self.language:
                form.add_field("language_code", self.language)
            form.add_field("file", wav_bytes, filename="speech.wav", content_type="audio/wav")
            try:
                session = await self._get_session()
                async with session.post(self.API_URL, data=form) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        return str(data.get("text") or "").strip()
                    detail = (await resp.text())[:300]
                    if resp.status == 401:
                        raise STTError("ElevenLabs rejected the API key for speech-to-text (check its permissions).")
                    if resp.status in (429, 500, 502, 503, 504) and attempt == 1:
                        await asyncio.sleep(2)
                        continue
                    log.error("ElevenLabs STT HTTP %s: %s", resp.status, detail)
                    raise STTError(f"Speech-to-text failed (HTTP {resp.status}).")
            except asyncio.TimeoutError:
                if attempt == 1:
                    continue
                raise STTError("Speech-to-text timed out.")
            except aiohttp.ClientError as exc:
                if attempt == 1:
                    await asyncio.sleep(1)
                    continue
                raise STTError("Couldn't reach the speech-to-text service.") from exc
        return ""


def create_stt_provider(settings: Settings) -> STTProvider | None:
    if not settings.elevenlabs_api_key:
        return None
    return ElevenLabsSTT(settings.elevenlabs_api_key, settings.stt_model, settings.stt_language)
