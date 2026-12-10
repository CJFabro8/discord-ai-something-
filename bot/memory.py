"""Conversation history and long-term memory, backed by SQLite.

Two separate stores:

* **Recent conversation context** (``messages`` table): the last N exchanges in
  a channel/DM, used as chat history. Bounded per channel so the database does
  not grow forever, and reset-able with /reset.
* **Long-term memory** (``memories`` table): a curated profile per user —
  preferences, personal details they chose to share, recurring topics,
  relationship notes and notable events. Memories are *extracted* by the AI
  from conversations (see ``ai.MemoryExtractor``); not every message is saved.

Retrieval combines full-text relevance (SQLite FTS5 / BM25), importance and
recency, so only memories relevant to the current message are sent to the AI.
Nothing is loaded into RAM in bulk: every query is LIMITed.
"""

from __future__ import annotations

import math
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Any

from bot.database import Database

MEMORY_KINDS = ("preference", "personal", "topic", "relationship", "event", "note")

_WORD_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9'_-]{1,}")
_STOPWORDS = frozenset(
    """a about above after again against all am an and any are aren't as at be because been before being below
    between both but by can can't cannot could couldn't did didn't do does doesn't doing don't down during each few
    for from further had hadn't has hasn't have haven't having he he'd he'll he's her here here's hers herself him
    himself his how how's i i'd i'll i'm i've if in into is isn't it it's its itself let's me more most mustn't my
    myself no nor not of off on once only or other ought our ours ourselves out over own same shan't she she'd
    she'll she's should shouldn't so some such than that that's the their theirs them themselves then there there's
    these they they'd they'll they're they've this those through to too under until up very was wasn't we we'd we'll
    we're we've were weren't what what's when when's where where's which while who who's whom why why's with won't
    would wouldn't you you'd you'll you're you've your yours yourself yourselves hey hi hello yeah yes ok okay lol
    like just really got get gonna wanna think know want also still well much thing things something user seris""".split()
)


def keywords(text: str, limit: int = 24) -> list[str]:
    seen: list[str] = []
    for match in _WORD_RE.finditer(text.lower()):
        word = match.group(0).strip("'_-")
        if len(word) < 3 or word in _STOPWORDS or word in seen:
            continue
        seen.append(word)
        if len(seen) >= limit:
            break
    return seen


def similarity(a: str, b: str) -> float:
    """Jaccard similarity of keyword sets (0..1)."""
    sa, sb = set(keywords(a, 64)), set(keywords(b, 64))
    if not sa or not sb:
        return 1.0 if a.strip().lower() == b.strip().lower() else 0.0
    return len(sa & sb) / len(sa | sb)


def scope_for(channel_id: int | None, user_id: int, is_dm: bool) -> str:
    return f"dm:{user_id}" if is_dm or channel_id is None else f"c:{channel_id}"


@dataclass
class Memory:
    id: int
    user_id: int
    kind: str
    content: str
    importance: int
    private: bool
    created_at: float
    updated_at: float
    score: float = 0.0

    @classmethod
    def from_row(cls, row: sqlite3.Row, score: float = 0.0) -> "Memory":
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            kind=row["kind"],
            content=row["content"],
            importance=row["importance"],
            private=bool(row["private"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            score=score,
        )


@dataclass
class HistoryMessage:
    id: int
    role: str
    author_name: str
    user_id: int | None
    content: str
    source: str
    created_at: float


class MemoryStore:
    def __init__(self, db: Database, retention_per_scope: int = 1000, max_memories_per_user: int = 400) -> None:
        self.db = db
        self.retention = retention_per_scope
        self.max_memories = max_memories_per_user
        self._inserts_since_prune: dict[str, int] = {}

    # ------------------------------------------------------------------ users
    async def touch_user(self, user_id: int, display_name: str, count_message: bool = True) -> dict[str, Any]:
        now = time.time()
        inc = 1 if count_message else 0

        def _do(c: sqlite3.Connection) -> dict[str, Any]:
            c.execute(
                """INSERT INTO users(user_id, display_name, first_seen, last_seen, message_count, messages_since_extract)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET
                     display_name=excluded.display_name,
                     last_seen=excluded.last_seen,
                     message_count=users.message_count + ?,
                     messages_since_extract=users.messages_since_extract + ?""",
                (user_id, display_name[:100], now, now, inc, inc, inc, inc),
            )
            row = c.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
            return dict(row)

        return await self.db.run(_do)

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        row = await self.db.fetchone("SELECT * FROM users WHERE user_id=?", (user_id,))
        return dict(row) if row else None

    async def mark_extracted(self, user_id: int) -> None:
        await self.db.execute("UPDATE users SET messages_since_extract=0 WHERE user_id=?", (user_id,))

    async def set_relationship(self, user_id: int, text: str) -> None:
        await self.db.execute("UPDATE users SET relationship=? WHERE user_id=?", (text.strip()[:600], user_id))

    # --------------------------------------------------------------- history
    async def add_message(
        self,
        *,
        scope: str,
        guild_id: int | None,
        channel_id: int | None,
        user_id: int | None,
        role: str,
        author_name: str,
        content: str,
        source: str = "text",
    ) -> int:
        content = content.strip()[:6000]
        now = time.time()

        def _do(c: sqlite3.Connection) -> int:
            cur = c.execute(
                """INSERT INTO messages(scope, guild_id, channel_id, user_id, role, author_name, content, source, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (scope, guild_id, channel_id, user_id, role, author_name[:100], content, source, now),
            )
            return cur.lastrowid

        msg_id = await self.db.run(_do)
        count = self._inserts_since_prune.get(scope, 0) + 1
        self._inserts_since_prune[scope] = count
        if count >= 50:
            self._inserts_since_prune[scope] = 0
            await self.prune_scope(scope)
        return msg_id

    async def prune_scope(self, scope: str) -> int:
        """Keep only the newest ``retention`` messages for a scope (long-term memories are untouched)."""
        return await self.db.execute(
            """DELETE FROM messages WHERE scope=? AND id < COALESCE(
                 (SELECT id FROM messages WHERE scope=? ORDER BY id DESC LIMIT 1 OFFSET ?), 0)""",
            (scope, scope, self.retention - 1),
        )

    async def recent_history(self, scope: str, limit: int, char_budget: int) -> list[HistoryMessage]:
        rows = await self.db.fetchall(
            """SELECT id, role, author_name, user_id, content, source, created_at FROM messages
               WHERE scope=? AND id > COALESCE((SELECT reset_after_id FROM scope_state WHERE scope=?), 0)
               ORDER BY id DESC LIMIT ?""",
            (scope, scope, limit),
        )
        picked: list[HistoryMessage] = []
        used = 0
        for r in rows:  # newest first
            used += len(r["content"]) + len(r["author_name"]) + 4
            if picked and used > char_budget:
                break
            picked.append(HistoryMessage(r["id"], r["role"], r["author_name"], r["user_id"], r["content"], r["source"], r["created_at"]))
        picked.reverse()
        return picked

    async def recent_user_messages(self, user_id: int, scope: str, limit: int = 8) -> list[str]:
        rows = await self.db.fetchall(
            "SELECT content FROM messages WHERE user_id=? AND scope=? AND role='user' ORDER BY id DESC LIMIT ?",
            (user_id, scope, limit),
        )
        return [r["content"] for r in reversed(rows)]

    async def pop_last_turn(self, scope: str) -> str | None:
        """Delete the latest reply(s) and the user message before them; return that user message (for retry)."""

        def _do(c: sqlite3.Connection) -> str | None:
            marker = c.execute("SELECT COALESCE((SELECT reset_after_id FROM scope_state WHERE scope=?), 0)", (scope,)).fetchone()[0]
            rows = c.execute(
                "SELECT id, role, content FROM messages WHERE scope=? AND id>? ORDER BY id DESC LIMIT 20", (scope, marker)
            ).fetchall()
            to_delete, user_text = [], None
            for row in rows:
                to_delete.append(row["id"])
                if row["role"] == "user":
                    user_text = row["content"]
                    break
            if user_text is None:
                return None
            c.executemany("DELETE FROM messages WHERE id=?", [(i,) for i in to_delete])
            return user_text

        return await self.db.run(_do)

    async def reset_scope(self, scope: str) -> None:
        now = time.time()

        def _do(c: sqlite3.Connection) -> None:
            max_id = c.execute("SELECT COALESCE(MAX(id), 0) FROM messages WHERE scope=?", (scope,)).fetchone()[0]
            c.execute(
                """INSERT INTO scope_state(scope, reset_after_id, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(scope) DO UPDATE SET reset_after_id=excluded.reset_after_id, updated_at=excluded.updated_at""",
                (scope, max_id, now),
            )

        await self.db.run(_do)

    async def delete_user_messages(self, user_id: int) -> int:
        return await self.db.execute("DELETE FROM messages WHERE user_id=?", (user_id,))

    # -------------------------------------------------------------- memories
    async def add_memory(
        self,
        user_id: int,
        kind: str,
        content: str,
        importance: int = 3,
        private: bool = False,
    ) -> tuple[int, bool]:
        """Store a memory, merging with a near-duplicate if one exists.

        Returns ``(memory_id, created)``; ``created`` is False when an existing
        memory was updated instead (e.g. "favourite colour is green" replacing
        "favourite colour is blue").
        """
        content = " ".join(content.split())[:500]
        if not content:
            raise ValueError("Memory content is empty")
        kind = kind if kind in MEMORY_KINDS else "note"
        importance = max(1, min(5, int(importance)))
        now = time.time()
        candidates = await self._fts_candidates(user_id, content, limit=8, include_private=True)

        def _do(c: sqlite3.Connection) -> tuple[int, bool]:
            best: tuple[float, sqlite3.Row] | None = None
            for row in candidates:
                if row["kind"] != kind and kind != "note":
                    continue
                sim = similarity(row["content"], content)
                if best is None or sim > best[0]:
                    best = (sim, row)
            if best is not None and best[0] >= 0.6:
                existing = best[1]
                c.execute(
                    """UPDATE memories SET content=?, importance=MAX(importance, ?), updated_at=?,
                       private=MIN(private, ?) WHERE id=?""",
                    (content, importance, now, int(private), existing["id"]),
                )
                return existing["id"], False
            cur = c.execute(
                """INSERT INTO memories(user_id, kind, content, importance, private, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (user_id, kind, content, importance, int(private), now, now),
            )
            new_id = cur.lastrowid
            # Keep each profile bounded: drop the least important, least recently used memories first.
            if self.max_memories > 0:
                c.execute(
                    """DELETE FROM memories WHERE id IN (
                         SELECT id FROM memories WHERE user_id=? AND id != ?
                         ORDER BY importance ASC, COALESCE(last_accessed, updated_at) ASC
                         LIMIT MAX(0, (SELECT COUNT(*) FROM memories WHERE user_id=?) - ?))""",
                    (user_id, new_id, user_id, self.max_memories),
                )
            return new_id, True

        return await self.db.run(_do)

    async def _fts_candidates(self, user_id: int, text: str, limit: int, include_private: bool) -> list[sqlite3.Row]:
        words = keywords(text)
        if not words:
            return []
        match = " OR ".join(f'"{w}"' for w in words)
        private_clause = "" if include_private else "AND m.private=0"
        return await self.db.fetchall(
            f"""SELECT m.*, bm25(memories_fts) AS rank FROM memories_fts
                JOIN memories m ON m.id = memories_fts.rowid
                WHERE memories_fts MATCH ? AND m.user_id=? {private_clause}
                ORDER BY rank LIMIT ?""",
            (match, user_id, limit),
        )

    async def retrieve(self, user_id: int, query: str, k: int, include_private: bool) -> list[Memory]:
        """Select the memories most relevant to ``query`` for this user."""
        if k <= 0:
            return []
        now = time.time()
        candidates = await self._fts_candidates(user_id, query, limit=k * 4, include_private=include_private)
        private_clause = "" if include_private else "AND private=0"
        # Core facts (high importance) are always eligible, even without keyword overlap.
        core = await self.db.fetchall(
            f"""SELECT *, 0.0 AS rank FROM memories WHERE user_id=? AND importance>=4 {private_clause}
                ORDER BY importance DESC, updated_at DESC LIMIT 6""",
            (user_id,),
        )
        recent = await self.db.fetchall(
            f"""SELECT *, 0.0 AS rank FROM memories WHERE user_id=? {private_clause}
                ORDER BY updated_at DESC LIMIT 3""",
            (user_id,),
        )
        best_rank = min((r["rank"] for r in candidates), default=0.0)  # bm25: more negative = better
        scored: dict[int, Memory] = {}

        def score(row: sqlite3.Row, relevance: float) -> float:
            age_days = max(0.0, (now - row["updated_at"]) / 86400)
            recency = math.exp(-age_days / 45)
            return 0.55 * relevance + 0.30 * (row["importance"] / 5) + 0.15 * recency

        for r in candidates:
            rel = (r["rank"] / best_rank) if best_rank < 0 else 0.5
            scored[r["id"]] = Memory.from_row(r, score(r, rel))
        for r in list(core) + list(recent):
            if r["id"] not in scored:
                scored[r["id"]] = Memory.from_row(r, score(r, 0.0))
        result = sorted(scored.values(), key=lambda m: m.score, reverse=True)[:k]
        if result:
            ids = [m.id for m in result]
            placeholders = ",".join("?" * len(ids))
            await self.db.execute(
                f"UPDATE memories SET last_accessed=?, access_count=access_count+1 WHERE id IN ({placeholders})",
                (now, *ids),
            )
        return result

    async def list_memories(self, user_id: int, limit: int = 25, offset: int = 0) -> list[Memory]:
        rows = await self.db.fetchall(
            "SELECT * FROM memories WHERE user_id=? ORDER BY importance DESC, updated_at DESC LIMIT ? OFFSET ?",
            (user_id, limit, offset),
        )
        return [Memory.from_row(r) for r in rows]

    async def count_memories(self, user_id: int | None = None) -> int:
        if user_id is None:
            row = await self.db.fetchone("SELECT COUNT(*) FROM memories")
        else:
            row = await self.db.fetchone("SELECT COUNT(*) FROM memories WHERE user_id=?", (user_id,))
        return int(row[0]) if row else 0

    async def forget(self, user_id: int, memory_id: int) -> bool:
        return await self.db.execute("DELETE FROM memories WHERE id=? AND user_id=?", (memory_id, user_id)) > 0

    async def clear_memories(self, user_id: int) -> int:
        def _do(c: sqlite3.Connection) -> int:
            n = c.execute("DELETE FROM memories WHERE user_id=?", (user_id,)).rowcount
            c.execute("UPDATE users SET relationship='' WHERE user_id=?", (user_id,))
            return n

        return await self.db.run(_do)

    async def forget_everything(self, user_id: int) -> tuple[int, int]:
        """Delete a user's memories, their stored messages and their profile."""

        def _do(c: sqlite3.Connection) -> tuple[int, int]:
            mem = c.execute("DELETE FROM memories WHERE user_id=?", (user_id,)).rowcount
            msg = c.execute("DELETE FROM messages WHERE user_id=?", (user_id,)).rowcount
            c.execute("DELETE FROM users WHERE user_id=?", (user_id,))
            return mem, msg

        return await self.db.run(_do)

    async def export_user(self, user_id: int) -> dict[str, Any]:
        user = await self.get_user(user_id)
        mems = await self.db.fetchall("SELECT * FROM memories WHERE user_id=? ORDER BY id", (user_id,))
        msgs = await self.db.fetchall(
            "SELECT scope, role, author_name, content, source, created_at FROM messages WHERE user_id=? ORDER BY id DESC LIMIT 500",
            (user_id,),
        )
        return {
            "exported_at": time.time(),
            "user": user,
            "memories": [dict(r) for r in mems],
            "recent_messages": [dict(r) for r in reversed(msgs)],
        }

    async def stats(self) -> dict[str, int]:
        def _do(c: sqlite3.Connection) -> dict[str, int]:
            return {
                "users": c.execute("SELECT COUNT(*) FROM users").fetchone()[0],
                "messages": c.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
                "memories": c.execute("SELECT COUNT(*) FROM memories").fetchone()[0],
            }

        return await self.db.read(_do)

    # --------------------------------------------------------- guild settings
    async def guild_settings(self, guild_id: int | None) -> dict[str, Any]:
        if guild_id is None:
            return {"personality": None, "voice_id": None, "autospeak": 1}
        row = await self.db.fetchone("SELECT * FROM guild_settings WHERE guild_id=?", (guild_id,))
        return dict(row) if row else {"personality": None, "voice_id": None, "autospeak": 1}

    async def update_guild_settings(self, guild_id: int, **changes: Any) -> None:
        allowed = {"personality", "voice_id", "autospeak"}
        changes = {k: v for k, v in changes.items() if k in allowed}
        if not changes:
            return
        now = time.time()

        def _do(c: sqlite3.Connection) -> None:
            c.execute(
                "INSERT OR IGNORE INTO guild_settings(guild_id, updated_at) VALUES (?, ?)",
                (guild_id, now),
            )
            sets = ", ".join(f"{k}=?" for k in changes)
            c.execute(f"UPDATE guild_settings SET {sets}, updated_at=? WHERE guild_id=?", (*changes.values(), now, guild_id))

        await self.db.run(_do)

    # ------------------------------------------------------------------ flags
    async def get_flag(self, key: str, default: str | None = None) -> str | None:
        row = await self.db.fetchone("SELECT value FROM flags WHERE key=?", (key,))
        return row["value"] if row else default

    async def set_flag(self, key: str, value: str | None) -> None:
        if value is None:
            await self.db.execute("DELETE FROM flags WHERE key=?", (key,))
        else:
            await self.db.execute(
                """INSERT INTO flags(key, value, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (key, value, time.time()),
            )

    async def husband_mode(self, user_id: int) -> bool:
        return await self.get_flag(f"husband_mode:{user_id}") == "1"
