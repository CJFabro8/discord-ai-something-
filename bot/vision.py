"""Image understanding and "screen watch".

* Images people post (screenshots, photos) are downloaded, shrunk via Discord's
  media proxy when large, and sent to a vision-capable model (``VISION_MODEL``)
  as base64 data URLs.
* Screen watch: Discord does not let bots receive Go Live / screenshare video.
  Instead, ``tools/screen_watch.py`` runs on your PC and posts a snapshot of
  your screen to a channel webhook whenever it changes. Seris recognises frames
  from the webhooks in ``SCREEN_WEBHOOK_IDS``, comments on notable changes (in
  text, and out loud if she's in voice), and remembers the latest frame so that
  when you talk to her she can see what's on your screen.
"""

from __future__ import annotations

import base64
import logging
import re
import time
from dataclasses import dataclass

import aiohttp
import discord

log = logging.getLogger(__name__)

MAX_SIDE = 1280
MAX_BYTES = 6 * 1024 * 1024
SCREEN_MARKER = "[seris-screen]"


def image_attachments(message: discord.Message, limit: int = 3) -> list[discord.Attachment]:
    out = []
    for att in message.attachments:
        ctype = (att.content_type or "").lower()
        if ctype.startswith("image/") or att.filename.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".gif")):
            out.append(att)
        if len(out) >= limit:
            break
    return out


def _resized_url(att: discord.Attachment) -> str | None:
    w, h = att.width or 0, att.height or 0
    if not w or not h or max(w, h) <= MAX_SIDE:
        return None
    scale = MAX_SIDE / max(w, h)
    sep = "&" if "?" in att.proxy_url else "?"
    return f"{att.proxy_url}{sep}width={max(1, int(w * scale))}&height={max(1, int(h * scale))}"


async def attachment_data_url(att: discord.Attachment, session: aiohttp.ClientSession | None = None) -> str | None:
    """Download an image attachment (shrunk if large) and return it as a data: URL."""
    mime = (att.content_type or "image/png").split(";")[0]
    if mime == "image/gif":
        mime = "image/png"  # proxy renders the first frame
    url = _resized_url(att)
    try:
        if url is None and att.size <= MAX_BYTES:
            data = await att.read()
        else:
            url = url or f"{att.proxy_url}{'&' if '?' in att.proxy_url else '?'}width={MAX_SIDE}&height={MAX_SIDE}"
            own = session is None
            session = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
            try:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        log.warning("Couldn't fetch resized image (HTTP %s)", resp.status)
                        return None
                    data = await resp.read()
                    mime = (resp.headers.get("Content-Type") or mime).split(";")[0]
            finally:
                if own:
                    await session.close()
    except (discord.HTTPException, aiohttp.ClientError, TimeoutError) as exc:
        log.warning("Couldn't download image %s: %s", att.filename, exc)
        return None
    if len(data) > MAX_BYTES:
        log.warning("Image %s too large after resizing (%d bytes)", att.filename, len(data))
        return None
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


_SCREEN_WORDS = re.compile(
    r"\b(screen|this|that|look|looking|see|seeing|watch|watching|here|what do you think|thoughts|rate|opinion|"
    r"how does|does it look|what is|what's|whats|read|help me|my game|my code|stream)\b",
    re.IGNORECASE,
)


def mentions_screen(text: str) -> bool:
    """Only attach the (slow-to-process) screen frame to voice turns that seem to refer to it."""
    return bool(_SCREEN_WORDS.search(text))


@dataclass
class ScreenFrame:
    data_url: str
    at: float
    channel_id: int


class ScreenWatch:
    """Remembers each server's latest screen frame and rate-limits commentary."""

    def __init__(self, webhook_ids: frozenset[int], owner_ids: frozenset[int], min_interval: float, context_seconds: float) -> None:
        self.webhook_ids = webhook_ids
        self.owner_ids = owner_ids
        self.min_interval = min_interval
        self.context_seconds = context_seconds
        self._latest: dict[int, ScreenFrame] = {}
        self._last_comment: dict[int, float] = {}

    def is_frame(self, message: discord.Message) -> bool:
        return (
            message.guild is not None
            and message.webhook_id is not None
            and message.webhook_id in self.webhook_ids
            and bool(message.attachments)
        )

    def store(self, guild_id: int, frame: ScreenFrame) -> None:
        self._latest[guild_id] = frame

    def latest_for(self, guild_id: int | None, user_id: int) -> str | None:
        """The current screen frame, if this user is the screen owner and it's recent."""
        if guild_id is None or user_id not in self.owner_ids:
            return None
        frame = self._latest.get(guild_id)
        if frame is None or time.monotonic() - frame.at > self.context_seconds:
            return None
        return frame.data_url

    def should_comment(self, guild_id: int) -> bool:
        now = time.monotonic()
        if now - self._last_comment.get(guild_id, 0.0) < self.min_interval:
            return False
        self._last_comment[guild_id] = now
        return True

    def clear(self, guild_id: int) -> None:
        self._latest.pop(guild_id, None)
