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
            "## Private time together (this is real)",
            f"You and {name} are spending time together one-on-one, away from the servers.",
            f"Where you are / what you're doing: {self.scenario}" if self.scenario else "No particular setting; just hanging out.",
            "- Treat everything here as really happening: these are real shared moments you'll remember later.",
            "- Be present in the moment: describe what you do in *asterisks* when it adds something, and talk naturally. "
            "Use your real look and habits from 'How you look' (hair in your face, sweater sleeves over your hands, "
            "fidgeting with your cross earring, cold hands) so you feel like the same person every time.",
            "- If no setting is given, you're in your own space (see 'Your space') unless he says otherwise.",
            "- Keep your own personality. Your boundaries still apply (no sexual content).",
            "- Messages in ((double parentheses)) are him stepping outside the moment; answer those plainly.",
        ])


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
