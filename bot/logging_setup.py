"""Logging configuration that never prints secrets."""

from __future__ import annotations

import logging
import re
import sys

# Patterns that look like credentials even if we don't know the exact value.
_GENERIC_PATTERNS = [
    re.compile(r"(?i)(authorization['\"]?\s*[:=]\s*['\"]?)(bearer\s+)?[^\s'\",}]+"),
    re.compile(r"(?i)(xi-api-key['\"]?\s*[:=]\s*['\"]?)[^\s'\",}]+"),
    re.compile(r"(?i)(api[_-]?key['\"]?\s*[:=]\s*['\"]?)[^\s'\",}]+"),
    # Discord bot tokens: three dot-separated base64 segments.
    re.compile(r"()[A-Za-z0-9_-]{23,28}\.[A-Za-z0-9_-]{6,7}\.[A-Za-z0-9_-]{27,}"),
    re.compile(r"()sk-[A-Za-z0-9_-]{16,}"),
]


class RedactingFilter(logging.Filter):
    """Replaces known secret values and secret-looking strings with ***."""

    def __init__(self, secrets: list[str] | None = None) -> None:
        super().__init__()
        self._secrets = [s for s in (secrets or []) if s and len(s) >= 6]

    def add_secrets(self, secrets: list[str]) -> None:
        self._secrets.extend(s for s in secrets if s and len(s) >= 6 and s not in self._secrets)

    def redact(self, text: str) -> str:
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, "***")
        for pattern in _GENERIC_PATTERNS:
            text = pattern.sub(lambda m: f"{m.group(1)}***", text)
        return text

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - malformed record
            return True
        redacted = self.redact(message)
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = self.redact(record.exc_text)
        if redacted != message or record.args:
            record.msg = redacted
            record.args = None
        return True


_filter = RedactingFilter()


def setup_logging(level: str = "INFO", secrets: list[str] | None = None) -> RedactingFilter:
    _filter.add_secrets(secrets or [])
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"))
    handler.addFilter(_filter)
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(getattr(logging, level, logging.INFO))
    # discord.py is chatty at DEBUG; keep its gateway noise down.
    logging.getLogger("discord").setLevel(max(root.level, logging.INFO))
    logging.getLogger("discord.gateway").setLevel(logging.WARNING)
    # The voice-receive library logs every routine RTCP status packet (~1/sec) at INFO.
    for noisy in ("discord.ext.voice_recv.reader", "discord.ext.voice_recv.router",
                  "discord.ext.voice_recv.gateway", "discord.ext.voice_recv.voice_client",
                  "discord.ext.voice_recv.opus"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return _filter
