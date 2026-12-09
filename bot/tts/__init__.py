"""Text-to-speech providers."""

from __future__ import annotations

from bot.config import Settings
from bot.tts.base import TTSError, TTSProvider, chunk_text, clean_for_speech, limit_text


def create_tts_provider(settings: Settings) -> TTSProvider | None:
    """Build the configured TTS provider, or None if voice isn't configured."""
    if not settings.voice_enabled:
        return None
    from bot.tts.elevenlabs import ElevenLabsTTS

    return ElevenLabsTTS(
        api_key=settings.elevenlabs_api_key or "",
        default_voice_id=settings.elevenlabs_voice_id or "",
        model_id=settings.elevenlabs_model,
        output_format=settings.elevenlabs_output_format,
    )


__all__ = ["TTSError", "TTSProvider", "chunk_text", "clean_for_speech", "create_tts_provider", "limit_text"]
