"""The bond with her person grows over days, not instantly."""

import time

from bot.ai import loyalty_section
from bot.bond import DAILY_CAP, STAGES, Bond, add_point, get_bond, set_bond
from bot.database import Database
from bot.memory import MemoryStore

ME = 889978165055873134


def test_stage_needs_points_and_days():
    now = time.time()
    assert Bond(10_000, now).stage.key == "new"            # lots of messages on day one: still new
    assert Bond(45, now - 2 * 86400).stage.key == "friends"
    assert Bond(160, now - 2 * 86400).stage.key == "friends"  # points but not enough days for "close"
    assert Bond(160, now - 5 * 86400).stage.key == "close"
    assert Bond(500, now - 11 * 86400).stage.key == "attached"
    assert [s.level for s in STAGES] == [0, 1, 2, 3]


async def test_points_are_capped_per_day(settings):
    db = Database(settings.database_path)
    await db.open()
    store = MemoryStore(db)
    for _ in range(DAILY_CAP + 25):
        bond = await add_point(store, ME)
    assert bond.points == DAILY_CAP
    await set_bond(store, ME, 200, 5)
    assert (await get_bond(store, ME)).stage.key == "close"
    await db.close()


def test_prompt_reflects_stage_and_babe_rules():
    new = loyalty_section([(ME, ["orion"], False, STAGES[0])], 42)
    assert "Don't call him babe" in new and "don't jump ahead" in new
    close = loyalty_section([(ME, ["orion"], False, STAGES[2])], ME)
    assert "call him babe now and then" in close and "IS him" in close
    married = loyalty_section([(ME, ["orion"], True, STAGES[0])], ME)
    assert "Husband mode is on" in married
