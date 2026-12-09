"""Server awareness: Seris remembers what happens in the servers she's in.

* Every human message in every server Seris can see is recorded in
  ``observed_messages`` (not just messages sent to her). Bot messages, DMs and
  age-restricted channels are skipped. Deleted Discord messages are deleted here
  too, and raw messages expire after ``OBSERVE_RETENTION_DAYS``.
* A background job periodically summarises each server's new messages into
  ``server_digests``: notable events, drama, conflicts, running jokes. These
  summaries are her long-term memory of each server.
* **Where she may talk about it:** only in the gossip server(s)
  (``GOSSIP_GUILD_IDS``) or in DMs with ``GOSSIP_USER_IDS``. Everywhere else she
  only gets light context from the current channel and is told not to discuss
  drama or other servers.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
import discord

from bot.ai import AIError, LiteRouterClient, parse_json_object
from bot.config import Settings
from bot.database import Database
from bot.memory import keywords

log = logging.getLogger(__name__)


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%b %d %H:%M UTC")


@dataclass
class ObservedLine:
    guild_name: str
    channel_name: str
    author_name: str
    content: str
    created_at: float


class ObserverStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def record(self, message: discord.Message, content: str) -> None:
        guild = message.guild
        assert guild is not None
        channel_name = getattr(message.channel, "name", None) or "unknown"
        author = message.author
        await self.db.execute(
            """INSERT OR IGNORE INTO observed_messages
               (message_id, guild_id, guild_name, channel_id, channel_name, user_id, author_name, content, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                message.id,
                guild.id,
                guild.name[:100],
                message.channel.id,
                channel_name[:100],
                author.id,
                (getattr(author, "display_name", None) or author.name)[:100],
                content[:2000],
                message.created_at.timestamp() if message.created_at else time.time(),
            ),
        )

    async def delete_messages(self, message_ids: list[int]) -> int:
        if not message_ids:
            return 0
        placeholders = ",".join("?" * len(message_ids))
        return await self.db.execute(f"DELETE FROM observed_messages WHERE message_id IN ({placeholders})", message_ids)

    async def channel_recent(self, channel_id: int, limit: int, exclude_message_id: int | None) -> list[ObservedLine]:
        rows = await self.db.fetchall(
            """SELECT guild_name, channel_name, author_name, content, created_at FROM observed_messages
               WHERE channel_id=? AND message_id != ? ORDER BY id DESC LIMIT ?""",
            (channel_id, exclude_message_id or 0, limit),
        )
        return [ObservedLine(*tuple(r)) for r in reversed(rows)]

    async def search(self, query: str, limit: int) -> list[ObservedLine]:
        words = keywords(query)
        if not words:
            return []
        match = " OR ".join(f'"{w}"' for w in words)
        rows = await self.db.fetchall(
            """SELECT o.guild_name, o.channel_name, o.author_name, o.content, o.created_at
               FROM observed_fts JOIN observed_messages o ON o.id = observed_fts.rowid
               WHERE observed_fts MATCH ? ORDER BY bm25(observed_fts) LIMIT ?""",
            (match, limit),
        )
        return [ObservedLine(*tuple(r)) for r in rows]

    async def recent_digests(self, limit: int) -> list[sqlite3.Row]:
        rows = await self.db.fetchall("SELECT * FROM server_digests ORDER BY period_end DESC LIMIT ?", (limit,))
        return list(rows)

    async def search_digests(self, query: str, limit: int) -> list[sqlite3.Row]:
        words = keywords(query)
        if not words:
            return []
        match = " OR ".join(f'"{w}"' for w in words)
        return await self.db.fetchall(
            """SELECT d.* FROM digests_fts JOIN server_digests d ON d.id = digests_fts.rowid
               WHERE digests_fts MATCH ? ORDER BY bm25(digests_fts) LIMIT ?""",
            (match, limit),
        )

    async def guilds_needing_digest(self, min_messages: int, max_age: float) -> list[tuple[int, int, int]]:
        """Return (guild_id, last_digested_row_id, new_count) for servers with enough new messages."""
        now = time.time()

        def _do(c: sqlite3.Connection) -> list[tuple[int, int, int]]:
            out = []
            for (guild_id,) in c.execute("SELECT DISTINCT guild_id FROM observed_messages").fetchall():
                row = c.execute("SELECT value FROM flags WHERE key=?", (f"digest_last:{guild_id}",)).fetchone()
                last_id = int(row[0]) if row else 0
                count, oldest = c.execute(
                    "SELECT COUNT(*), MIN(created_at) FROM observed_messages WHERE guild_id=? AND id>?",
                    (guild_id, last_id),
                ).fetchone()
                if count >= min_messages or (count >= 5 and oldest and now - oldest >= max_age):
                    out.append((guild_id, last_id, count))
            return out

        return await self.db.read(_do)

    async def messages_since(self, guild_id: int, after_id: int, limit: int) -> list[sqlite3.Row]:
        return await self.db.fetchall(
            "SELECT * FROM observed_messages WHERE guild_id=? AND id>? ORDER BY id LIMIT ?", (guild_id, after_id, limit)
        )

    async def save_digest(self, guild_id: int, guild_name: str, summary: str, drama: bool, start: float, end: float, last_row_id: int) -> None:
        now = time.time()

        def _do(c: sqlite3.Connection) -> None:
            if summary:
                c.execute(
                    """INSERT INTO server_digests(guild_id, guild_name, summary, drama, period_start, period_end, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (guild_id, guild_name, summary[:3000], int(drama), start, end, now),
                )
            c.execute(
                """INSERT INTO flags(key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (f"digest_last:{guild_id}", str(last_row_id), now),
            )

        await self.db.run(_do)

    async def prune(self, observe_days: int, digest_days: int) -> tuple[int, int]:
        now = time.time()

        def _do(c: sqlite3.Connection) -> tuple[int, int]:
            a = c.execute("DELETE FROM observed_messages WHERE created_at < ?", (now - observe_days * 86400,)).rowcount
            b = c.execute("DELETE FROM server_digests WHERE period_end < ?", (now - digest_days * 86400,)).rowcount
            return a, b

        return await self.db.run(_do)

    async def stats(self) -> dict[str, int]:
        def _do(c: sqlite3.Connection) -> dict[str, int]:
            return {
                "observed": c.execute("SELECT COUNT(*) FROM observed_messages").fetchone()[0],
                "digests": c.execute("SELECT COUNT(*) FROM server_digests").fetchone()[0],
                "servers": c.execute("SELECT COUNT(DISTINCT guild_id) FROM observed_messages").fetchone()[0],
            }

        return await self.db.read(_do)


_DIGEST_PROMPT = """You keep a diary of what happens in the Discord server "{guild}" for an AI member named {name}.
Below are recent messages (oldest first). Write a compact summary of what's worth remembering long-term:
notable events, drama and arguments (who vs who, about what, how it ended), announcements, relationships
forming or falling apart, running jokes, and anything people will probably bring up again.
Name the people involved. Skip greetings, spam and mundane chatter. Don't invent anything.
If nothing notable happened, use an empty summary.

Respond with ONLY JSON: {{"summary": "...", "drama": true/false}}

Messages:
{messages}"""


class Observer:
    """Records server messages, builds digests in the background and supplies prompt context."""

    def __init__(self, settings: Settings, store: ObserverStore, ai: LiteRouterClient, flags_getter) -> None:
        self.settings = settings
        self.store = store
        self.ai = ai
        self._get_flag = flags_getter
        self._task: asyncio.Task | None = None

    # -------------------------------------------------------------- policy
    def gossip_allowed(self, guild_id: int | None, user_id: int) -> bool:
        if guild_id is None:
            return user_id in self.settings.gossip_user_ids
        return guild_id in self.settings.gossip_guild_ids

    @staticmethod
    def should_record(message: discord.Message) -> bool:
        if message.guild is None or message.author.bot or message.webhook_id is not None:
            return False
        channel = message.channel
        is_nsfw = getattr(channel, "is_nsfw", None)
        if callable(is_nsfw) and is_nsfw():
            return False
        return True

    # ------------------------------------------------------------- context
    async def context_for(self, *, guild_id: int | None, channel_id: int | None, user_id: int, query: str, exclude_message_id: int | None) -> tuple[str, bool]:
        """Return (prompt section, gossip_allowed)."""
        if self.gossip_allowed(guild_id, user_id):
            return await self._gossip_context(query), True
        if guild_id is None or channel_id is None:
            return "", False
        lines = await self.store.channel_recent(channel_id, 12, exclude_message_id)
        if not lines:
            return "", False
        text = "\n".join(f"- {l.author_name}: {l.content[:300]}" for l in lines)
        return (
            "## Recent chatter in this channel (not necessarily addressed to you)\n"
            "Use it only to follow what's going on here.\n" + text
        ), False

    async def _gossip_context(self, query: str) -> str:
        digests = list(await self.store.search_digests(query, 6))
        seen = {d["id"] for d in digests}
        for d in await self.store.recent_digests(10):
            if d["id"] not in seen and len(digests) < 12:
                digests.append(d)
                seen.add(d["id"])
        snippets = await self.store.search(query, 12)
        parts = [
            "## What's been happening in your servers\n"
            "You're somewhere you're allowed to gossip: you may talk about drama, other servers and what people "
            "have been up to, in your own voice. Stick to what's in these notes; don't invent events."
        ]
        if digests:
            parts.append("Server diary (most relevant/recent):\n" + "\n".join(
                f"- [{d['guild_name']}, {_when(d['period_end'])}]{' (drama)' if d['drama'] else ''} {d['summary']}"
                for d in sorted(digests, key=lambda d: d["period_end"], reverse=True)
            ))
        if snippets:
            parts.append("Matching messages people actually sent:\n" + "\n".join(
                f"- [{s.guild_name} #{s.channel_name}, {_when(s.created_at)}] {s.author_name}: {s.content[:300]}"
                for s in snippets
            ))
        if not digests and not snippets:
            parts.append("(You haven't seen anything notable yet.)")
        return "\n\n".join(parts)

    # ------------------------------------------------------------ digests
    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        if self._task:
            self._task.cancel()

    async def _loop(self) -> None:
        await asyncio.sleep(120)
        while True:
            try:
                if await self._get_flag("maintenance") != "1":
                    await self.run_digests()
                    await self.store.prune(self.settings.observe_retention_days, self.settings.digest_retention_days)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Server digest job failed")
            await asyncio.sleep(1800)

    async def run_digests(self, name: str = "Seris") -> int:
        made = 0
        for guild_id, last_id, _count in await self.store.guilds_needing_digest(self.settings.digest_min_messages, 6 * 3600):
            rows = await self.store.messages_since(guild_id, last_id, 200)
            if not rows:
                continue
            budget, lines = 14000, []
            for r in rows:
                line = f"[#{r['channel_name']}] {r['author_name']}: {r['content'][:400]}"
                budget -= len(line)
                if budget < 0:
                    break
                lines.append((r, line))
            used = [r for r, _ in lines]
            prompt = _DIGEST_PROMPT.format(guild=used[0]["guild_name"], name=name, messages="\n".join(l for _, l in lines))
            try:
                raw = await self.ai.chat(
                    [{"role": "user", "content": prompt}],
                    model=self.settings.memory_model, temperature=0.2, max_tokens=500, json_mode=True, retries=1,
                )
            except AIError as exc:
                log.warning("Digest for guild %s failed: %s", guild_id, exc)
                continue
            data = parse_json_object(raw)
            summary = str(data.get("summary") or "").strip()
            await self.store.save_digest(
                guild_id, used[0]["guild_name"], summary, bool(data.get("drama")),
                used[0]["created_at"], used[-1]["created_at"], used[-1]["id"],
            )
            if summary:
                made += 1
                log.info("Saved server digest for %s", used[0]["guild_name"])
        return made
