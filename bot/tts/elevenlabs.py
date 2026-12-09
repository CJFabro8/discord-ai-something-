"""ElevenLabs text-to-speech provider (async, streaming to disk)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import aiohttp

from bot.tts.base import TTSError, TTSProvider

log = logging.getLogger(__name__)

API_ROOT = "https://api.elevenlabs.io/v1"


class ElevenLabsTTS(TTSProvider):
    name = "elevenlabs"

    def __init__(
        self,
        api_key: str,
        default_voice_id: str,
        model_id: str = "eleven_multilingual_v2",
        output_format: str = "mp3_44100_128",
        timeout: float = 60.0,
        stability: float = 0.55,
        similarity_boost: float = 0.8,
        style: float = 0.1,
        speed: float = 1.0,
    ) -> None:
        self._api_key = api_key
        self.default_voice_id = default_voice_id
        self.model_id = model_id
        self.output_format = output_format
        self.file_extension = "mp3" if output_format.startswith("mp3") else "audio"
        self._timeout = timeout
        self.voice_settings = {
            "stability": stability,
            "similarity_boost": similarity_boost,
            "style": style,
            "use_speaker_boost": True,
            "speed": speed,
        }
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

    async def synthesize(self, text: str, out_path: Path, voice_id: str | None = None, model_id: str | None = None) -> Path:
        voice = voice_id or self.default_voice_id
        url = f"{API_ROOT}/text-to-speech/{voice}/stream"
        body = {
            "text": text,
            "model_id": model_id or self.model_id,
            "voice_settings": self.voice_settings,
        }
        params = {"output_format": self.output_format}
        for attempt in range(1, 4):
            try:
                session = await self._get_session()
                async with session.post(url, json=body, params=params, headers={"Accept": "audio/mpeg"}) as resp:
                    if resp.status == 200:
                        out_path.parent.mkdir(parents=True, exist_ok=True)
                        size = 0
                        with open(out_path, "wb") as fh:
                            async for chunk in resp.content.iter_chunked(16384):
                                fh.write(chunk)
                                size += len(chunk)
                        if size == 0:
                            raise TTSError("ElevenLabs returned empty audio.")
                        return out_path
                    detail = (await resp.text())[:300]
                    if resp.status == 401:
                        raise TTSError("ElevenLabs rejected the API key (check ELEVENLABS_API_KEY).")
                    if resp.status == 404 or "voice_not_found" in detail:
                        raise TTSError("That ElevenLabs voice ID wasn't found (check ELEVENLABS_VOICE_ID or /voice set).")
                    if resp.status == 402 or "quota" in detail.lower():
                        raise TTSError("The ElevenLabs character quota is used up for now.")
                    if resp.status == 429 or resp.status >= 500:
                        if attempt < 3:
                            delay = float(resp.headers.get("Retry-After", 2 * attempt))
                            log.warning("ElevenLabs HTTP %s; retrying in %.1fs", resp.status, delay)
                            await asyncio.sleep(min(delay, 15))
                            continue
                        raise TTSError("ElevenLabs is busy or rate-limiting right now. Try again shortly.")
                    log.error("ElevenLabs HTTP %s: %s", resp.status, detail)
                    raise TTSError(f"ElevenLabs returned an error (HTTP {resp.status}).")
            except asyncio.TimeoutError:
                if attempt < 3:
                    continue
                raise TTSError("ElevenLabs took too long to generate audio.")
            except aiohttp.ClientError as exc:
                if attempt < 3:
                    await asyncio.sleep(attempt)
                    continue
                raise TTSError("Couldn't reach ElevenLabs.") from exc
        raise TTSError("Speech generation failed.")

    async def list_voices(self) -> list[tuple[str, str]]:
        session = await self._get_session()
        try:
            async with session.get(f"{API_ROOT}/voices") as resp:
                if resp.status != 200:
                    raise TTSError(f"Couldn't list voices (HTTP {resp.status}).")
                data = await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise TTSError("Couldn't reach ElevenLabs to list voices.") from exc
        voices = []
        for v in data.get("voices", []):
            labels = v.get("labels") or {}
            desc = ", ".join(str(x) for x in (labels.get("gender"), labels.get("accent"), labels.get("age")) if x)
            voices.append((v.get("voice_id", ""), f"{v.get('name', '?')}" + (f" ({desc})" if desc else "")))
        return voices
