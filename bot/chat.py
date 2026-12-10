"""Conversation pipeline shared by text chat, /speak and voice."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass

import discord

from bot.ai import AIError, AIVisionUnsupported, LiteRouterClient, MemoryExtractor, SpeakerContext, build_messages, is_repetitive
from bot.config import Settings
from bot.bond import add_point, get_bond
from bot.memory import MemoryStore, scope_for
from bot.personality import Personality, PersonalityManager

log = logging.getLogger(__name__)

DISCORD_LIMIT = 2000
SAFE_MENTIONS = discord.AllowedMentions(everyone=False, roles=False, users=False, replied_user=False)


@dataclass
class ReplyResult:
    text: str
    personality: Personality
    scope: str


def split_message(text: str, limit: int = DISCORD_LIMIT) -> list[str]:
    """Split text into Discord-sized messages, preferring paragraph/sentence breaks and keeping code fences balanced."""
    text = text.strip()
    parts: list[str] = []
    while len(text) > limit:
        window = text[:limit]
        cut = max(window.rfind("\n\n"), window.rfind("\n"))
        if cut < limit // 3:
            cut = max(window.rfind(". "), window.rfind("! "), window.rfind("? "))
            cut = cut + 1 if cut >= limit // 3 else -1
        if cut < limit // 3:
            cut = window.rfind(" ")
        if cut < limit // 3:
            cut = limit
        piece, text = text[:cut].rstrip(), text[cut:].lstrip()
        if piece.count("```") % 2 == 1:  # close an open code block and reopen it in the next part
            piece += "\n```"
            text = "```\n" + text
        parts.append(piece)
    if text:
        parts.append(text)
    return parts


def message_to_text(message: discord.Message, bot_user: discord.ClientUser) -> str:
    """Convert a Discord message into plain text for the AI (mentions → names)."""
    content = message.content
    content = re.sub(rf"<@!?{bot_user.id}>", "", content)
    for user in message.mentions:
        if user.id != bot_user.id:
            content = re.sub(rf"<@!?{user.id}>", f"@{user.display_name}", content)
    for role in message.role_mentions:
        content = content.replace(f"<@&{role.id}>", f"@{role.name}")
    for channel in message.channel_mentions:
        content = content.replace(f"<#{channel.id}>", f"#{channel.name}")
    content = re.sub(r"<a?:(\w+):\d+>", r":\1:", content)
    extras = []
    for att in message.attachments[:4]:
        kind = "image" if (att.content_type or "").startswith("image/") else "file"
        extras.append(f"[shared an {kind}: {att.filename}]")
    if message.stickers:
        extras.append(f"[sent a sticker: {message.stickers[0].name}]")
    content = " ".join([content.strip(), *extras]).strip()
    return content[:4000] or "(pinged you without saying anything)"


class ConversationService:
    def __init__(
        self,
        settings: Settings,
        ai: LiteRouterClient,
        store: MemoryStore,
        personalities: PersonalityManager,
        extractor: MemoryExtractor,
        observer=None,
    ) -> None:
        self.observer = observer
        self.settings = settings
        self.ai = ai
        self.store = store
        self.personalities = personalities
        self.extractor = extractor
        self._scope_locks: dict[str, asyncio.Lock] = {}
        self._last_message: dict[int, float] = {}

    def on_cooldown(self, user_id: int) -> bool:
        now = time.monotonic()
        last = self._last_message.get(user_id, 0.0)
        if now - last < self.settings.user_cooldown_seconds:
            return True
        self._last_message[user_id] = now
        if len(self._last_message) > 5000:
            cutoff = now - 3600
            self._last_message = {k: v for k, v in self._last_message.items() if v > cutoff}
        return False

    def _lock(self, scope: str) -> asyncio.Lock:
        lock = self._scope_locks.get(scope)
        if lock is None:
            if len(self._scope_locks) > 2000:
                self._scope_locks = {k: v for k, v in self._scope_locks.items() if v.locked()}
            lock = self._scope_locks[scope] = asyncio.Lock()
        return lock

    async def loyal_people(self, guild: discord.Guild | None) -> list[tuple]:
        """Her creator(s): names people might call them, husband mode, and current bond stage."""
        people = []
        for uid in sorted(self.settings.husband_user_ids | self.settings.owner_ids):
            names: list[str] = []
            member = guild.get_member(uid) if guild is not None else None
            for n in (getattr(member, "display_name", None), getattr(member, "global_name", None), getattr(member, "name", None)):
                if n and n not in names:
                    names.append(n)
            row = await self.store.get_user(uid)
            if row and row.get("display_name") and row["display_name"] not in names:
                names.append(row["display_name"])
            husband = uid in self.settings.husband_user_ids and await self.store.husband_mode(uid)
            people.append((uid, names, husband, (await get_bond(self.store, uid)).stage))
        return people

    async def personality_for(self, guild_id: int | None) -> Personality:
        settings = await self.store.guild_settings(guild_id)
        return self.personalities.get(settings.get("personality"))

    async def respond(
        self,
        *,
        author: discord.abc.User,
        guild: discord.Guild | None,
        channel_id: int | None,
        text: str,
        source: str = "text",
        voice_mode: bool = False,
        bot_user_id: int | None = None,
        message_id: int | None = None,
        extra_instruction: str | None = None,
        images: list[str] | None = None,
        record: bool = True,
        on_sentence=None,
        max_tokens: int | None = None,
        scope: str | None = None,
        location: str | None = None,
        private_memories: bool | None = None,
    ) -> ReplyResult:
        is_dm = guild is None
        scope = scope or scope_for(channel_id, author.id, is_dm)
        memories_private = is_dm if private_memories is None else private_memories
        display_name = getattr(author, "display_name", None) or author.name
        personality = await self.personality_for(guild.id if guild else None)

        async with self._lock(scope):
            user_row = await self.store.touch_user(author.id, display_name, count_message=record)
            if record and author.id in (self.settings.husband_user_ids | self.settings.owner_ids):
                await add_point(self.store, author.id)  # the bond grows slowly as they talk
            if record:
                await self.store.add_message(
                    scope=scope,
                    guild_id=guild.id if guild else None,
                    channel_id=channel_id,
                    user_id=author.id,
                    role="user",
                    author_name=display_name,
                    content=text,
                    source=source,
                )
            history = await self.store.recent_history(scope, self.settings.history_messages, self.settings.history_char_budget)
            recent_user = [h.content for h in history if h.user_id == author.id][-3:]
            query = " ".join(recent_user + [text])
            memories = await self.store.retrieve(author.id, query, self.settings.memory_top_k, include_private=is_dm)
            husband = author.id in self.settings.husband_user_ids and await self.store.husband_mode(author.id)
            speaker = SpeakerContext(author.id, display_name, user_row, memories, husband_mode=husband)
            location = location or ("a private DM" if is_dm else f"the server '{guild.name}'")
            server_context, gossip = "", False
            if self.observer is not None:
                server_context, gossip = await self.observer.context_for(
                    guild_id=guild.id if guild else None,
                    channel_id=channel_id,
                    user_id=author.id,
                    query=query,
                    exclude_message_id=message_id,
                )
            messages = build_messages(
                personality, speaker, history, location=location, voice_mode=voice_mode, bot_user_id=bot_user_id,
                server_context=server_context, gossip_allowed=gossip,
                reply_language=self.settings.reply_language,
                loyal_to=await self.loyal_people(guild),
            )
            if not record:
                messages.append({"role": "user", "content": f"[{display_name}]: {text}"})
            if extra_instruction:
                messages.append({"role": "system", "content": extra_instruction})
            temperature = personality.temperature
            streamer = SentenceStream(personality.name) if on_sentence is not None else None

            async def _on_delta(piece: str) -> None:
                assert streamer is not None
                for sentence in streamer.feed(piece):
                    await _safe_call(on_sentence, sentence)

            opts = {"temperature": temperature, "max_tokens": max_tokens, "on_delta": _on_delta if streamer else None}
            if images:
                vision_messages = attach_images(messages, images)
                try:
                    reply = await self.ai.chat(vision_messages, model=self.settings.vision_model, **opts)
                except AIVisionUnsupported:
                    log.warning("Model %s rejected images; answering without them", self.settings.vision_model)
                    messages.append({"role": "system", "content": "They shared an image, but you can't see images "
                                     "right now. Say so briefly in character if it matters."})
                    reply = await self.ai.chat(messages, **opts)
            else:
                reply = await self.ai.chat(messages, **opts)
            if streamer is not None:
                tail = streamer.flush()
                if tail:
                    await _safe_call(on_sentence, tail)
            reply = clean_reply(reply, personality.name)
            if streamer is None and is_repetitive(reply, history):
                log.info("Reply looked repetitive; regenerating")
                messages.append(
                    {
                        "role": "system",
                        "content": "Your draft reply repeated something you already said. Respond again with fresh wording and a different angle.",
                    }
                )
                try:
                    retry = clean_reply(
                        await self.ai.chat(messages, temperature=min(1.3, (temperature or self.settings.ai_temperature) + 0.2)),
                        personality.name,
                    )
                    if retry:
                        reply = retry
                except AIError:
                    pass
            if record:
                await self.record_assistant(scope, guild, channel_id, personality.name, reply, voice_mode)

        if record and self.extractor.should_extract(user_row, text):
            self.extractor.schedule(author.id, display_name, scope, personality.name, private=memories_private)
        return ReplyResult(text=reply, personality=personality, scope=scope)

    async def record_assistant(self, scope, guild, channel_id, name: str, reply: str, voice_mode: bool = False) -> None:
        await self.store.add_message(
            scope=scope,
            guild_id=guild.id if guild else None,
            channel_id=channel_id,
            user_id=None,
            role="assistant",
            author_name=name,
            content=reply,
            source="voice" if voice_mode else "text",
        )


async def _safe_call(fn, *args) -> None:
    try:
        await fn(*args)
    except Exception:
        log.exception("Streaming callback failed")


_SENTENCE_END = re.compile(r"[.!?…]+[\"')\]]*(?=\s)|\n+")


class SentenceStream:
    """Turns streamed text into speakable sentences as soon as each one is complete.

    The first sentence is released as early as possible (lowest latency); later
    ones are grouped to at least ~60 characters so speech doesn't sound choppy.
    Hidden <think>...</think> reasoning and a leading "Name:" are removed.
    """

    def __init__(self, name: str, first_min: int = 6, later_min: int = 40) -> None:
        self.name = name
        self.first_min = first_min
        self.later_min = later_min
        self._raw = ""
        self._pos = 0
        self._sent_any = False
        self._prefix_known = False

    def _clean(self) -> str:
        text = re.sub(r"<think>.*?</think>", "", self._raw, flags=re.DOTALL | re.IGNORECASE)
        lower = text.lower()
        if "<think>" in lower:
            text = text[: lower.index("<think>")]  # still inside hidden reasoning
        return re.sub(rf"^\s*\[?{re.escape(self.name)}\]?\s*:\s*", "", text, flags=re.IGNORECASE)

    def feed(self, piece: str) -> list[str]:
        self._raw += piece
        text = self._clean()
        if not self._prefix_known:
            # Wait until we can tell whether the model started with "Name:".
            if len(text.lstrip()) < len(self.name) + 3:
                return []
            self._prefix_known = True
        out: list[str] = []
        while True:
            pending = text[self._pos:]
            minimum = self.later_min if self._sent_any else self.first_min
            cut = next((m.end() for m in _SENTENCE_END.finditer(pending) if m.end() >= minimum), None)
            if cut is None:
                break
            sentence = pending[:cut].strip()
            self._pos += cut
            if sentence:
                out.append(sentence)
                self._sent_any = True
        return out

    def flush(self) -> str:
        text = self._clean()
        tail = text[self._pos:].strip()
        self._pos = len(text)
        return tail


def attach_images(messages: list[dict], images: list[str]) -> list[dict]:
    """Copy of messages with images added to the last user message (OpenAI-style content parts)."""
    out = [dict(m) for m in messages]
    for m in reversed(out):
        if m["role"] == "user":
            text = m["content"] if isinstance(m["content"], str) else ""
            m["content"] = [{"type": "text", "text": text}] + [
                {"type": "image_url", "image_url": {"url": url}} for url in images
            ]
            break
    return out


def clean_reply(reply: str, name: str) -> str:
    """Remove artefacts like a leading "[Seris]:" or "Seris:" that some models add."""
    reply = reply.strip()
    reply = re.sub(rf"^\[?{re.escape(name)}\]?\s*:\s*", "", reply, flags=re.IGNORECASE)
    reply = re.sub(r"@(everyone|here)", r"@​\1", reply)
    return reply.strip() or "…"
