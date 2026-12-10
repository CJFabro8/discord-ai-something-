"""Story mode for the control panel: a Narrator runs the scene, Seris is a character in it.

This is deliberately separate from Seris's normal chat brain:

* The **Narrator** writes the story (setting, side characters, and Seris's actions
  and dialogue) from a character sheet built from her personality file. You play
  yourself; the Narrator never writes your actions or lines.
* Nothing is memorized while you play: no memory extraction, no Discord history.
  The story lives in its own scratch log (scope ``story:<user id>``).
* **End & save** asks the AI for a title and short summary, saves that summary as
  ONE long-term memory (so Seris can remember the story in Discord), archives the
  full transcript in the ``stories`` table, and clears the scratch log.
  **Discard** just clears it.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import dataclass

from bot.ai import AIError, LiteRouterClient, parse_json_object
from bot.memory import HistoryMessage, MemoryStore
from bot.personality import Personality

log = logging.getLogger(__name__)

NARRATOR = "Narrator"

PRESETS = [
    {"id": "drive", "name": "🚗 Late-night drive", "scenario": "Driving around the city late at night, music on, nowhere to be."},
    {"id": "cafe", "name": "☕ Rainy café", "scenario": "A quiet café on a rainy afternoon, steam on the windows."},
    {"id": "room", "name": "🌙 Her room, 3am", "scenario": "Seris's dim bedroom at 3am, city lights through the window, neither of them sleeping."},
    {"id": "festival", "name": "🏮 Summer festival", "scenario": "A crowded night festival: food stalls, lanterns, fireworks later."},
    {"id": "noir", "name": "🕵️ Noir case", "scenario": "A rain-soaked 1940s city. A case lands on their desk that neither of them likes."},
    {"id": "fantasy", "name": "🗡️ Fantasy road", "scenario": "Two travellers on a forest road in a fantasy world, an inn somewhere ahead."},
    {"id": "space", "name": "🚀 Derelict ship", "scenario": "Boarding a silent derelict ship drifting past a gas giant."},
]


MODEL_FLAG = "story_model"


def scope_for_user(user_id: int) -> str:
    return f"story:{user_id}"


def _flag(user_id: int) -> str:
    return f"story_scene:{user_id}"


def character_sheet(p: Personality) -> str:
    parts = [f"### {p.name}", p.description.strip()]
    if p.appearance:
        parts.append("Looks: " + " ".join(p.appearance.split()))
    if p.traits:
        parts.append("Personality: " + "; ".join(p.traits))
    if p.speech_patterns:
        parts.append("How she talks: " + "; ".join(p.speech_patterns))
    if p.surroundings:
        parts.append("Her space: " + " ".join(p.surroundings.split()))
    return "\n".join(parts)


def narrator_system(p: Personality, player: str, scenario: str, married: bool) -> str:
    relation = (f"{p.name} and {player} are married; she's openly affectionate with him in her own dry way."
                if married else f"{p.name} knows {player} well and is loyal to him; they're close, not a couple.")
    return "\n\n".join([
        f"You are the Narrator of an interactive story. {player} plays himself (the player). {p.name} is a character "
        "you portray, along with everyone else in the world.",
        "## Scene\n" + (scenario or f"{p.name}'s dim bedroom late at night; nothing planned."),
        "## Characters\n" + character_sheet(p) + f"\n\n### {player}\nThe player. {relation}",
        "## How to narrate\n" + "\n".join([
            "- Write in third person, present tense, as a narrator: describe the setting, atmosphere, sounds, "
            f"what {p.name} does, her expressions and body language, and any side characters.",
            f"- {p.name}'s dialogue goes in \"double quotes\" and must sound like her character sheet (lowercase "
            "attitude, dry humour, 'babe'). Side characters speak in quotes too.",
            f"- Never write {player}'s actions, dialogue, thoughts or feelings. React to what he does, then stop at a "
            "moment that invites his next move.",
            "- Keep the story moving with small developments, but don't skip ahead or resolve things for him.",
            "- 1-3 short paragraphs per reply. Plain prose: no headings, lists, asterisks or meta commentary.",
            f"- {player}'s messages may describe actions in *asterisks*. Text in ((double parentheses)) is an "
            "out-of-character note to you, the Narrator: follow it, and if it needs an answer, reply briefly in ((...)).",
            "- Keep it non-explicit: no sexual content. Fade to black or steer the scene if needed.",
        ]),
    ])


def build_messages(p: Personality, player: str, scenario: str, married: bool,
                   history: list[HistoryMessage], extra: str | None = None) -> list[dict[str, str]]:
    messages: list[dict[str, str]] = [{"role": "system", "content": narrator_system(p, player, scenario, married)}]
    for h in history:
        if h.role == "assistant":
            messages.append({"role": "assistant", "content": h.content})
        else:
            messages.append({"role": "user", "content": f"{player}: {h.content}"})
    if len(messages) == 1:
        messages.append({"role": "user", "content": f"(Open the scene for {player} and {p.name}.)"})
    if extra:
        messages.append({"role": "system", "content": extra})
    return messages


_SUMMARY_PROMPT = """Here is a story that {player} and {name} just played out together.
Write a short title (max 6 words) and a summary of what happened in 2-3 sentences, past tense, naming them both,
focused on the moments worth remembering. Respond with ONLY JSON: {{"title": "...", "summary": "..."}}

Story:
{transcript}"""


@dataclass
class SavedStory:
    id: int
    title: str
    summary: str
    scenario: str
    created_at: float


class StoryService:
    def __init__(self, ai: LiteRouterClient, store: MemoryStore, memory_model: str | None = None) -> None:
        self.ai = ai
        self.store = store
        self.memory_model = memory_model

    # ------------------------------------------------------------ model
    async def model(self) -> str | None:
        """The model used for stories, or None to use the bot's default model."""
        return await self.store.get_flag(MODEL_FLAG)

    async def set_model(self, name: str | None) -> None:
        await self.store.set_flag(MODEL_FLAG, (name or "").strip() or None)

    async def test_model(self, name: str) -> None:
        """Raise AIError if the model doesn't answer (wrong name, no access...)."""
        await self.ai.chat([{"role": "user", "content": "Reply with the word ok."}], model=name, max_tokens=5, retries=1)

    # ------------------------------------------------------------ scene
    async def scenario(self, user_id: int) -> str:
        return await self.store.get_flag(_flag(user_id)) or ""

    async def set_scenario(self, user_id: int, scenario: str) -> None:
        await self.store.set_flag(_flag(user_id), scenario.strip()[:800] or None)

    async def history(self, user_id: int, limit: int = 60) -> list[HistoryMessage]:
        return await self.store.recent_history(scope_for_user(user_id), limit, 40000)

    # ---------------------------------------------------------- playing
    async def _narrate(self, p: Personality, user_id: int, player: str, married: bool, extra: str | None = None) -> str:
        history = await self.history(user_id, 40)
        messages = build_messages(p, player, await self.scenario(user_id), married, history, extra)
        text = await self.ai.chat(messages, model=await self.model(), max_tokens=500)
        await self.store.add_message(scope=scope_for_user(user_id), guild_id=None, channel_id=None, user_id=None,
                                     role="assistant", author_name=NARRATOR, content=text)
        return text

    async def send(self, p: Personality, user_id: int, player: str, married: bool, text: str) -> str:
        text = text.strip()[:4000]
        if not text:
            raise ValueError("Write something first.")
        await self.store.add_message(scope=scope_for_user(user_id), guild_id=None, channel_id=None, user_id=user_id,
                                     role="user", author_name=player, content=text)
        try:
            return await self._narrate(p, user_id, player, married)
        except AIError:
            await self.store.pop_last_turn(scope_for_user(user_id))  # don't leave an unanswered line behind
            raise

    async def continue_(self, p: Personality, user_id: int, player: str, married: bool) -> str:
        return await self._narrate(p, user_id, player, married,
                                   extra=f"Continue the story: narrate what happens next, without acting for {player}.")

    async def retry(self, p: Personality, user_id: int, player: str, married: bool) -> str:
        scope = scope_for_user(user_id)
        history = await self.history(user_id, 5)
        if not history or history[-1].role != "assistant":
            raise ValueError("Nothing to retry yet.")
        await self._delete_last_assistant(scope)
        return await self._narrate(p, user_id, player, married)

    async def _delete_last_assistant(self, scope: str) -> None:
        def _do(c: sqlite3.Connection) -> None:
            row = c.execute("SELECT id, role FROM messages WHERE scope=? ORDER BY id DESC LIMIT 1", (scope,)).fetchone()
            if row and row["role"] == "assistant":
                c.execute("DELETE FROM messages WHERE id=?", (row["id"],))

        await self.store.db.run(_do)

    # --------------------------------------------------------- finishing
    async def discard(self, user_id: int) -> None:
        await self.store.db.execute("DELETE FROM messages WHERE scope=?", (scope_for_user(user_id),))
        await self.set_scenario(user_id, "")

    async def end_and_save(self, p: Personality, user_id: int, player: str) -> SavedStory:
        history = await self.history(user_id, 200)
        if not any(h.role == "user" for h in history):
            raise ValueError("There's no story to save yet.")
        transcript = "\n\n".join(f"{player}: {h.content}" if h.role == "user" else h.content for h in history)
        raw = await self.ai.chat(
            [{"role": "user", "content": _SUMMARY_PROMPT.format(player=player, name=p.name, transcript=transcript[-24000:])}],
            model=await self.model() or self.memory_model, temperature=0.3, max_tokens=300, json_mode=True,
        )
        data = parse_json_object(raw)
        title = str(data.get("title") or "Untitled story").strip()[:80]
        summary = str(data.get("summary") or "").strip()[:420] or f"{player} and {p.name} played out a story together."
        scenario = await self.scenario(user_id)
        memory_id, _ = await self.store.add_memory(
            user_id, "event", f"Story with {p.name}, \"{title}\": {summary}", importance=4, private=False
        )
        now = time.time()
        story_id = await self.store.db.execute(
            "INSERT INTO stories(user_id, title, scenario, summary, transcript, memory_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, title, scenario, summary, json.dumps([[h.role, h.content] for h in history]), memory_id, now),
        )
        await self.discard(user_id)
        log.info("Saved story %s for user %s", story_id, user_id)
        return SavedStory(story_id, title, summary, scenario, now)

    async def saved(self, user_id: int, limit: int = 20) -> list[SavedStory]:
        rows = await self.store.db.fetchall(
            "SELECT id, title, summary, scenario, created_at FROM stories WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        )
        return [SavedStory(r["id"], r["title"], r["summary"], r["scenario"], r["created_at"]) for r in rows]

    async def delete_saved(self, user_id: int, story_id: int) -> bool:
        row = await self.store.db.fetchone("SELECT memory_id FROM stories WHERE id=? AND user_id=?", (story_id, user_id))
        if row is None:
            return False
        if row["memory_id"]:
            await self.store.forget(user_id, row["memory_id"])
        await self.store.db.execute("DELETE FROM stories WHERE id=? AND user_id=?", (story_id, user_id))
        return True
