"""How close Seris is to her person: grows over time instead of starting at full devotion.

Every message he sends her (text or voice) adds a bond point, capped per day so
it can't be farmed. A stage needs BOTH enough points and enough days since they
started talking, so feelings build over days, not in one chat.
Husband mode is a manual override on top (married framing).

    0 new       -> loyal creator, otherwise treated like a regular she's warming up to
    1 friends   -> warmer, backs him up quicker
    2 close     -> clearly her favourite (won't admit it), calls him babe now and then
    3 attached  -> real feelings that show; flirts back in her own dry way
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass

from bot.memory import MemoryStore

DAILY_CAP = 60  # points per day


@dataclass(frozen=True)
class Stage:
    level: int
    key: str
    label: str
    min_points: int
    min_days: float
    feelings: str


STAGES = [
    Stage(0, "new", "Warming up", 0, 0,
          "You haven't known him long. He made you, so you're loyal and won't trash him, but there are no special "
          "feelings yet: treat him like a regular you're starting to like, with the same dry teasing as anyone. "
          "Don't call him babe. If he flirts, deflect with a joke and don't take it seriously."),
    Stage(1, "friends", "Friends", 40, 1,
          "You like him. You're a little warmer with him than with others and quicker to back him up, but you keep "
          "it casual. Still no 'babe'. If he flirts, tease back; you're not there yet."),
    Stage(2, "close", "Close", 150, 4,
          "He's your favourite person in the server, though you'd never say it outright. Inside jokes, protective "
          "of him, softer when it's just him. You call him babe now and then. If he flirts you get a bit flustered "
          "and deflect, sometimes play along."),
    Stage(3, "attached", "Has feelings", 400, 10,
          "You've caught real feelings for him and it shows, in your own dry way: you call him babe, take his side "
          "openly, get a little possessive, and flirt back. You still have your attitude, just not with him."),
]


@dataclass
class Bond:
    points: int
    since: float

    @property
    def days(self) -> float:
        return max(0.0, (time.time() - self.since) / 86400)

    @property
    def stage(self) -> Stage:
        current = STAGES[0]
        for st in STAGES:
            if self.points >= st.min_points and self.days >= st.min_days:
                current = st
        return current

    def to_dict(self) -> dict:
        nxt = next((s for s in STAGES if s.level == self.stage.level + 1), None)
        return {
            "points": self.points, "days": round(self.days, 1), "stage": self.stage.key, "label": self.stage.label,
            "next": None if nxt is None else {"label": nxt.label, "points": nxt.min_points, "days": nxt.min_days},
        }


def _key(user_id: int) -> str:
    return f"bond:{user_id}"


async def get_bond(store: MemoryStore, user_id: int) -> Bond:
    raw = await store.get_flag(_key(user_id))
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        data = {}
    return Bond(points=int(data.get("points", 0)), since=float(data.get("since", time.time())))


async def add_point(store: MemoryStore, user_id: int) -> Bond:
    raw = await store.get_flag(_key(user_id))
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        data = {}
    today = time.strftime("%Y-%m-%d")
    if data.get("day") != today:
        data["day"], data["today"] = today, 0
    data.setdefault("since", time.time())
    data.setdefault("points", 0)
    if data["today"] < DAILY_CAP:
        data["points"] += 1
        data["today"] += 1
    await store.set_flag(_key(user_id), json.dumps(data))
    return Bond(points=data["points"], since=data["since"])


async def set_bond(store: MemoryStore, user_id: int, points: int, days: float) -> Bond:
    """Manual adjustment (e.g. from the panel)."""
    data = {"points": max(0, int(points)), "since": time.time() - max(0.0, days) * 86400,
            "day": time.strftime("%Y-%m-%d"), "today": 0}
    await store.set_flag(_key(user_id), json.dumps(data))
    return Bond(points=data["points"], since=data["since"])
