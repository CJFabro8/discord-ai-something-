"""Private hangout / roleplay with Seris on the control panel.

The controller (your user ID) chats with Seris one-on-one on the web panel,
optionally inside a setting ("late-night drive", "cooking dinner together").
It isn't treated as pretend: Seris is told this is really happening between
you two, and the conversation is fed into her normal long-term memory
extraction, so afterwards she remembers it in Discord like it actually happened.

* The chat has its own history (scope ``site:<user id>``), separate from any
  Discord channel.
* Memories saved from it are normal (not DM-private), so she can bring them up
  in servers. Her loyalty rules still stop her exposing private things about you.
* "End & remember" saves what happened right away and starts a fresh session.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass

from bot.memory import MemoryStore

PRESETS = [
    {"id": "drive", "name": "🚗 Late-night drive", "scenario": "Driving around the city late at night, music on, nowhere to be."},
    {"id": "cafe", "name": "☕ Café", "scenario": "Sitting in a quiet café on a rainy afternoon."},
    {"id": "dinner", "name": "🍝 Cooking dinner", "scenario": "Cooking dinner together in the kitchen."},
    {"id": "movie", "name": "🎬 Movie night", "scenario": "On the couch with snacks, picking a movie."},
    {"id": "walk", "name": "🌙 Night walk", "scenario": "Walking around the neighbourhood at night."},
    {"id": "gaming", "name": "🎮 Gaming", "scenario": "Playing games together, side by side."},
    {"id": "adventure", "name": "🗺️ Adventure", "scenario": "Exploring somewhere new together on a trip."},
]


@dataclass
class Hangout:
    scenario: str
    started_at: float

    def prompt(self, name: str) -> str:
        return "\n".join([
            "## Private time together (this is real), written like a story",
            f"You and {name} are spending time together one-on-one, away from the servers.",
            f"Where you are / what's happening: {self.scenario}" if self.scenario
            else "No setting given: you're in your own space (see 'Your space') unless he says otherwise.",
            "Treat everything here as really happening: these are real shared moments you'll remember later.",
            "",
            "How to write each reply (you are both the narrator and Seris):",
            "- Narrate in third person, present tense, as plain prose: what Seris does and how she looks doing it "
            "(use 'How you look': hair in her face, sweater sleeves over her hands, the cross earring, cold hands), "
            "the setting, sounds, small details, and any other people around.",
            "- Seris's spoken lines go in \"double quotes\" in her usual voice. Side characters can speak too, also in quotes.",
            f"- Never write {name}'s actions, thoughts or dialogue: react to what he does and leave room for his next move.",
            "- Now and then let something small happen (a song changes, a waiter comes by, it starts raining) to keep "
            "the scene alive, but don't rush it or take over.",
            "- Keep it to 1-3 short paragraphs. No headings, no lists, no asterisks.",
            "- His messages may use *asterisks* for actions. Messages in ((double parentheses)) are him stepping "
            "outside the story: answer those plainly as yourself, without narration.",
            "- Your personality and boundaries still apply (no sexual content); steer the scene away if needed.",
        ])

    @staticmethod
    def continue_instruction(name: str) -> str:
        return (f"{name} wants the scene to keep going. Continue the story from where it left off: narrate what "
                f"happens next and what Seris does or says, without writing anything for {name}.")


def _key(user_id: int) -> str:
    return f"hangout:{user_id}"


def scope_for_user(user_id: int) -> str:
    return f"site:{user_id}"


async def get_hangout(store: MemoryStore, user_id: int) -> Hangout | None:
    raw = await store.get_flag(_key(user_id))
    if not raw:
        return None
    try:
        return Hangout(**json.loads(raw))
    except (ValueError, TypeError):
        return None


async def set_hangout(store: MemoryStore, user_id: int, scenario: str) -> Hangout:
    hangout = Hangout(scenario=scenario.strip()[:800], started_at=time.time())
    await store.set_flag(_key(user_id), json.dumps(asdict(hangout)))
    return hangout


async def clear_hangout(store: MemoryStore, user_id: int) -> None:
    await store.set_flag(_key(user_id), None)
