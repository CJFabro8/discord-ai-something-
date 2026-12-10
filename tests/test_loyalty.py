"""Seris stays loyal to her creator/husband no matter who's talking."""

from types import SimpleNamespace

from bot.ai import SpeakerContext, build_messages
from bot.ai import LiteRouterClient, MemoryExtractor
from bot.chat import ConversationService
from bot.database import Database
from bot.memory import MemoryStore
from bot.personality import PersonalityManager

ORION = 889978165055873134


def test_loyalty_rules_in_prompt_for_other_speakers(settings):
    pm = PersonalityManager(settings.personalities_dir, "seris")
    pm.load()
    loyal = [(ORION, ["orion", "Orion"], False)]
    msgs = build_messages(pm.get(None), SpeakerContext(42, "Commton", None, []), [], location="x",
                          voice_mode=False, bot_user_id=1, loyal_to=loyal)
    system = msgs[0]["content"]
    assert '"orion"' in system and "your creator (not your partner)" in system and "husband mode is turned on" in system
    assert "never insult, mock" in system and "deleted" in system
    assert "IS him" not in system
    msgs = build_messages(pm.get(None), SpeakerContext(ORION, "orion", None, []), [], location="x",
                          voice_mode=False, bot_user_id=1, loyal_to=loyal)
    assert "IS him" in msgs[0]["content"]
    msgs = build_messages(pm.get(None), SpeakerContext(42, "Commton", None, []), [], location="x",
                          voice_mode=False, bot_user_id=1, loyal_to=[(ORION, ["orion"], True)])
    assert "your creator and your husband" in msgs[0]["content"]


async def test_loyal_people_resolves_names(settings):
    db = Database(settings.database_path)
    await db.open()
    store = MemoryStore(db)
    await store.touch_user(ORION, "orion")
    pm = PersonalityManager(settings.personalities_dir, "seris")
    pm.load()
    client = LiteRouterClient(settings)
    convo = ConversationService(settings, client, store, pm, MemoryExtractor(client, store, settings))
    guild = SimpleNamespace(get_member=lambda uid: SimpleNamespace(display_name="Orion ✦", global_name="Orion", name="orion_"))
    people = await convo.loyal_people(guild)
    assert people[0][:3] == (ORION, ["Orion ✦", "Orion", "orion_", "orion"], False)
    assert people[0][3].key == "new"
    await store.set_flag(f"husband_mode:{ORION}", "1")
    assert (await convo.loyal_people(guild))[0][2] is True
    await client.close()
    await db.close()
