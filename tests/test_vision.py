"""Images, screen watch, and English-only replies."""

import importlib.util
import json
import time
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web

from bot.ai import LiteRouterClient, MemoryExtractor
from bot.chat import ConversationService, attach_images
from bot.config import load_settings
from bot.database import Database
from bot.memory import MemoryStore
from bot.personality import PersonalityManager
from bot.vision import ScreenFrame, ScreenWatch
from tests.test_ai import _ok, provider  # noqa: F401

ME = 889978165055873134
PNG = "data:image/png;base64,iVBORw0KGgo="


def test_attach_images_targets_last_user_message():
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "[A]: look"}, {"role": "system", "content": "x"}]
    out = attach_images(msgs, [PNG])
    assert msgs[1]["content"] == "[A]: look"  # original untouched
    assert out[1]["content"][0] == {"type": "text", "text": "[A]: look"}
    assert out[1]["content"][1]["image_url"]["url"] == PNG


def test_screen_watch_rules():
    sw = ScreenWatch(frozenset({55}), frozenset({ME}), min_interval=20, context_seconds=120)
    frame_msg = SimpleNamespace(guild=object(), webhook_id=55, attachments=[1])
    assert sw.is_frame(frame_msg)
    assert not sw.is_frame(SimpleNamespace(guild=object(), webhook_id=66, attachments=[1]))
    sw.store(1, ScreenFrame(PNG, time.monotonic(), 9))
    assert sw.latest_for(1, ME) == PNG
    assert sw.latest_for(1, 123) is None  # only the screen owner's turns get the frame
    sw.store(2, ScreenFrame(PNG, time.monotonic() - 999, 9))
    assert sw.latest_for(2, ME) is None  # stale
    assert sw.should_comment(1) and not sw.should_comment(1)


async def _service(cfg):
    db = Database(cfg.database_path)
    await db.open()
    store = MemoryStore(db)
    pm = PersonalityManager(cfg.personalities_dir, "seris")
    pm.load()
    client = LiteRouterClient(cfg)
    return db, client, ConversationService(cfg, client, store, pm, MemoryExtractor(client, store, cfg))


async def test_images_sent_to_vision_model_and_english_rule(provider, env):  # noqa: F811
    env.setenv("VISION_MODEL", "vision-model")
    cfg = load_settings(load_dotenv_file=False)
    assert cfg.stt_language == "en"
    db, client, convo = await _service(cfg)
    provider.responses.append((200, _ok("cute cat"), {}))
    author = SimpleNamespace(id=1, name="a", display_name="A")
    r = await convo.respond(author=author, guild=None, channel_id=1, text="look at this", images=[PNG])
    body = provider.requests[-1]["body"]
    assert r.text == "cute cat" and body["model"] == "vision-model"
    assert body["messages"][-1]["content"][1]["type"] == "image_url"
    assert "Always reply in English" in body["messages"][0]["content"]
    await client.close()
    await db.close()


async def test_vision_unsupported_falls_back(provider, settings):  # noqa: F811
    cfg = load_settings(load_dotenv_file=False)
    db, client, convo = await _service(cfg)
    provider.responses += [(400, {"error": {"message": "This model does not support image input"}}, {}),
                           (200, _ok("can't see it babe"), {})]
    author = SimpleNamespace(id=1, name="a", display_name="A")
    r = await convo.respond(author=author, guild=None, channel_id=1, text="look", images=[PNG])
    assert r.text == "can't see it babe"
    assert all(isinstance(m["content"], str) for m in provider.requests[-1]["body"]["messages"])
    await client.close()
    await db.close()


async def test_unrecorded_turn_not_saved(provider, settings):  # noqa: F811
    cfg = load_settings(load_dotenv_file=False)
    db, client, convo = await _service(cfg)
    provider.responses.append((200, _ok("SKIP"), {}))
    author = SimpleNamespace(id=1, name="a", display_name="A")
    await convo.respond(author=author, guild=None, channel_id=1, text="(screen)", images=[PNG], record=False)
    assert provider.requests[-1]["body"]["messages"][-1]["content"][0]["text"] == "[A]: (screen)"
    assert (await convo.store.stats())["messages"] == 0
    await client.close()
    await db.close()


def _load_screen_watch():
    path = Path(__file__).resolve().parent.parent / "tools" / "screen_watch.py"
    spec = importlib.util.spec_from_file_location("screen_watch", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_screen_watch_change_detection():
    sw = _load_screen_watch()
    shot = SimpleNamespace(bgra=bytes(range(256)) * 400)
    a = sw.fingerprint(shot)
    assert sw.changed_fraction(b"", a) == 1.0
    assert sw.changed_fraction(a, a) == 0.0


async def test_screen_watch_posts_multipart():
    sw = _load_screen_watch()
    got = {}

    async def handler(request):
        form = await request.post()
        got["payload"] = json.loads(form["payload_json"])
        got["file"] = form["files[0]"].file.read()
        return web.json_response({})

    app = web.Application()
    app.router.add_post("/api/webhooks/1/abc", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    import asyncio

    await asyncio.to_thread(sw.post, f"http://127.0.0.1:{port}/api/webhooks/1/abc", b"\xff\xd8jpeg", "screen.jpg", "image/jpeg")
    await runner.cleanup()
    assert got["payload"]["content"] == "[seris-screen]" and got["file"] == b"\xff\xd8jpeg"
