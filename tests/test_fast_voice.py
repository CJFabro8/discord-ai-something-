"""Faster call replies: streamed AI output spoken sentence by sentence."""

import json
from types import SimpleNamespace

import pytest
from aiohttp import web

from bot.ai import LiteRouterClient, MemoryExtractor
from bot.chat import ConversationService, SentenceStream
from bot.config import load_settings
from bot.database import Database
from bot.memory import MemoryStore
from bot.personality import PersonalityManager
from bot.vision import mentions_screen
from bot.voice import speech_chunks


def test_sentence_stream_releases_first_sentence_early():
    s = SentenceStream("Seris")
    out = []
    for piece in ["Ser", "is: hey ", "babe. ", "that took you long enough. ", "anyway, the answer is four. ", "bye"]:
        out += s.feed(piece)
    assert out[0] == "hey babe."  # spoken while the rest is still generating
    assert " ".join(out + [s.flush()]) == "hey babe. that took you long enough. anyway, the answer is four. bye"


def test_sentence_stream_hides_reasoning():
    s = SentenceStream("Seris")
    out = []
    for piece in ["<think>let me think. ", "ok.</think>", "sure thing. ", "done"]:
        out += s.feed(piece)
    assert out == ["sure thing."] and s.flush() == "done"


def test_speech_chunks_short_first():
    text = " ".join(f"Sentence {i} is right here." for i in range(40))
    chunks = speech_chunks(text, 400)
    assert len(chunks[0]) <= 160 and all(len(c) <= 400 for c in chunks)
    assert " ".join(chunks) == text


def test_mentions_screen():
    assert mentions_screen("what do you think of this")
    assert not mentions_screen("hey how was your day")


@pytest.fixture
async def sse_provider(env):
    async def handler(request):
        body = await request.json()
        assert body["stream"] is True and body["max_tokens"] == 220
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        for piece in ["hey ", "babe. ", "i heard you ", "loud and clear. ", "now what?"]:
            await resp.write(f"data: {json.dumps({'choices': [{'delta': {'content': piece}}]})}\n\n".encode())
        await resp.write(b"data: [DONE]\n\n")
        return resp

    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    env.setenv("LITEROUTER_BASE_URL", f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1")
    yield
    await runner.cleanup()


async def test_streamed_voice_reply(sse_provider):
    cfg = load_settings(load_dotenv_file=False)
    assert cfg.voice_tts_model == "eleven_flash_v2_5" and cfg.listen_silence_seconds == 0.7
    db = Database(cfg.database_path)
    await db.open()
    store = MemoryStore(db)
    pm = PersonalityManager(cfg.personalities_dir, "seris")
    pm.load()
    client = LiteRouterClient(cfg)
    convo = ConversationService(cfg, client, store, pm, MemoryExtractor(client, store, cfg))
    spoken = []

    async def on_sentence(s):
        spoken.append(s)

    r = await convo.respond(
        author=SimpleNamespace(id=1, name="a", display_name="A"), guild=None, channel_id=1, text="can you hear me",
        voice_mode=True, on_sentence=on_sentence, max_tokens=cfg.voice_max_tokens,
    )
    assert r.text == "hey babe. i heard you loud and clear. now what?"
    assert spoken[0] == "hey babe." and " ".join(spoken) == r.text
    assert (await store.stats())["messages"] == 2  # still saved to history
    await client.close()
    await db.close()
