"""Provider-neutral text-to-speech interface.

To add a new provider (e.g. OpenAI TTS, Azure, Piper), subclass
:class:`TTSProvider`, implement ``synthesize`` and register it in
``bot/tts/__init__.py``. Nothing else in the bot needs to change.
"""

from __future__ import annotations

import abc
import re
from pathlib import Path


class TTSError(Exception):
    """A user-presentable TTS failure."""


class TTSProvider(abc.ABC):
    name: str = "base"
    file_extension: str = "mp3"

    @abc.abstractmethod
    async def synthesize(self, text: str, out_path: Path, voice_id: str | None = None, model_id: str | None = None) -> Path:
        """Render ``text`` to an audio file at ``out_path`` and return the path.

        ``model_id`` optionally overrides the provider's default model (e.g. a faster one for live calls)."""

    async def list_voices(self) -> list[tuple[str, str]]:
        """Return (voice_id, label) pairs, if the provider supports listing."""
        return []

    async def close(self) -> None:
        return None


_CUSTOM_EMOJI = re.compile(r"<a?:(\w+):\d+>")
_MENTION = re.compile(r"<[@#][!&]?\d+>")
_URL = re.compile(r"https?://\S+")
_RP_ACTION = re.compile(r"(?<![*\w])\*(?!\*)[^*\n]{2,300}\*(?!\*)")
_CODE_BLOCK = re.compile(r"```.*?```", re.DOTALL)
_MARKDOWN = re.compile(r"(\*\*|__|\*|_|~~|`|\|\||^#+\s*|^>\s?)", re.MULTILINE)
_EMOJI = re.compile(
    "[\U0001F300-\U0001FAFF\U00002700-\U000027BF\U0001F1E6-\U0001F1FF\U00002600-\U000026FF\U0000FE0F]+"
)
_SPACES = re.compile(r"[ \t]+")


def clean_for_speech(text: str) -> str:
    """Strip Discord markup that sounds bad when read aloud."""
    text = _CODE_BLOCK.sub(" (code omitted) ", text)
    text = _RP_ACTION.sub(" ", text)  # roleplay *actions* aren't read aloud
    text = _CUSTOM_EMOJI.sub("", text)
    text = _MENTION.sub("", text)
    text = _URL.sub("a link", text)
    text = _MARKDOWN.sub("", text)
    text = _EMOJI.sub("", text)
    text = re.sub(r"^\s*[-•]\s+", "", text, flags=re.MULTILINE)
    text = _SPACES.sub(" ", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+|\n+")


def chunk_text(text: str, max_chars: int) -> list[str]:
    """Split text into speakable chunks at sentence boundaries (each <= max_chars)."""
    sentences = [s.strip() for s in _SENTENCE_END.split(text) if s and s.strip()]
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        while len(sentence) > max_chars:
            cut = sentence.rfind(" ", 0, max_chars)
            cut = cut if cut > max_chars // 3 else max_chars
            piece, sentence = sentence[:cut].strip(), sentence[cut:].strip()
            if current:
                chunks.append(current)
                current = ""
            chunks.append(piece)
        if not sentence:
            continue
        if current and len(current) + 1 + len(sentence) > max_chars:
            chunks.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        chunks.append(current)
    return chunks


def limit_text(text: str, max_chars: int) -> tuple[str, bool]:
    """Trim text to max_chars at a sentence boundary when possible. Returns (text, truncated)."""
    if len(text) <= max_chars:
        return text, False
    cut = text[:max_chars]
    boundary = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "), cut.rfind("\n"))
    if boundary > max_chars // 2:
        cut = cut[: boundary + 1]
    return cut.strip(), True
