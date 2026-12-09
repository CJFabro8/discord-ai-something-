import json
from types import SimpleNamespace

import pytest
from aiohttp import web

from bot.ai import AIError, LiteRouterClient, MemoryExtractor, SpeakerContext, build_messages, is_repetitive, parse_json_object
from bot.chat import ConversationService, clean_reply, split_message
from bot.config import load_settings
from bot.database import Database
from bot.logging_setup import RedactingFilter
from bot.memory import HistoryMessage, MemoryStore
from bot.personality import PersonalityManager


class FakeProvider:
    """A tiny OpenAI-compatible server for tests."""

    def __init__(self):
        self.requests = []
        self.responses = []  # list of (status, body, headers)

    async def handler(self, request):
        body = await request.json()
        self.requests.append({"body": body, "auth": request.headers.get("Authorization")})
        status, payload, headers = self.responses.pop(0) if self.responses else (200, _ok("default reply"), {})
        return web.json_response(payload, status=status, headers=headers)


def _ok(text):
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


@pytest.fixture
async def provider(env, aiohttp_unused_port=None):
    fake = FakeProvider()
    app = web.Application()
    app.router.add_post("/v1/chat/completions", fake.handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    env.setenv("LITEROUTER_BASE_URL", f"http://127.0.0.1:{port}/v1")
    yield fake
    await runner.cleanup()


@pytest.fixture
def cfg(provider):
    return load_settings(load_dotenv_file=False)


async def test_chat_success_sends_auth_and_model(provider, cfg):
    provider.responses.append((200, _ok("<think>hidden</think>Hello there"), {}))
    client = LiteRouterClient(cfg)
    out = await client.chat([{"role": "user", "content": "hi"}])
    await client.close()
    assert out == "Hello there"
    assert provider.requests[0]["auth"] == "Bearer test-literouter-key"
    assert provider.requests[0]["body"]["model"] == "test-model"


async def test_rate_limit_retry(provider, cfg):
    provider.responses += [(429, {"error": {"message": "slow down"}}, {"Retry-After": "0.5"}), (200, _ok("ok now"), {})]
    client = LiteRouterClient(cfg)
    assert await client.chat([{"role": "user", "content": "hi"}]) == "ok now"
    await client.close()


async def test_server_error_retry_then_success(provider, cfg):
    provider.responses += [(502, {"error": "bad gateway"}, {}), (200, _ok("recovered"), {})]
    client = LiteRouterClient(cfg)
    assert await client.chat([{"role": "user", "content": "hi"}]) == "recovered"
    await client.close()


async def test_auth_error_is_friendly_and_secret_free(provider, cfg):
    provider.responses.append((401, {"error": {"message": "invalid key test-literouter-key"}}, {}))
    client = LiteRouterClient(cfg)
    with pytest.raises(AIError) as exc:
        await client.chat([{"role": "user", "content": "hi"}])
    await client.close()
    assert "test-literouter-key" not in str(exc.value)


async def test_penalty_params_dropped_if_rejected(provider, cfg):
    provider.responses += [(400, {"error": {"message": "frequency_penalty is not supported"}}, {}), (200, _ok("fine"), {})]
    client = LiteRouterClient(cfg)
    assert await client.chat([{"role": "user", "content": "hi"}]) == "fine"
    assert "frequency_penalty" in provider.requests[0]["body"]
    assert "frequency_penalty" not in provider.requests[1]["body"]
    await client.close()


def test_parse_json_object():
    assert parse_json_object('```json\n{"memories": [], "relationship": null}\n```') == {"memories": [], "relationship": None}
    assert parse_json_object("Sure! {\"a\": 1} hope that helps") == {"a": 1}
    assert parse_json_object("nothing") == {}


def test_build_messages_distinguishes_users(settings):
    pm = PersonalityManager(settings.personalities_dir, "seris")
    pm.load()
    hist = [
        HistoryMessage(1, "user", "Alex", 1, "I got a new cat", "text", 0),
        HistoryMessage(2, "assistant", "Seris", None, "Aww!", "text", 0),
        HistoryMessage(3, "user", "Sam", 2, "what about me?", "voice", 0),
    ]
    msgs = build_messages(pm.get(None), SpeakerContext(2, "Sam", None, []), hist, location="x", voice_mode=True, bot_user_id=9)
    assert msgs[0]["role"] == "system" and "replying to **Sam**" in msgs[0]["content"]
    assert "spoken aloud" in msgs[0]["content"]
    assert msgs[1]["content"] == "[Alex]: I got a new cat"
    assert msgs[3]["content"].startswith("[Sam] (spoken in voice)")


def test_repetition_and_cleanup():
    hist = [HistoryMessage(1, "assistant", "Seris", None, "Hey there! How's your day going so far?", "text", 0)]
    assert is_repetitive("Hey there! How's your day going so far?", hist)
    assert not is_repetitive("I just finished reading about octopuses.", hist)
    assert clean_reply("[Seris]: hi @everyone", "Seris") == "hi @​everyone"


def test_split_message():
    text = ("word " * 900).strip()
    parts = split_message(text)
    assert all(len(p) <= 2000 for p in parts) and "".join(p.replace(" ", "") for p in parts) == text.replace(" ", "")
    code = "```py\n" + ("x = 1\n" * 500) + "```"
    parts = split_message(code)
    assert all(p.count("```") % 2 == 0 for p in parts)


def test_redaction():
    f = RedactingFilter(["supersecretvalue"])
    assert "supersecretvalue" not in f.redact("token=supersecretvalue")
    assert "abc123" not in f.redact("Authorization: Bearer abc123")
    assert "sk-abcdefghijklmnopqrstu" not in f.redact("key sk-abcdefghijklmnopqrstu")


async def test_end_to_end_conversation_and_memory_extraction(provider, cfg, tmp_path):
    db = Database(cfg.database_path)
    await db.open()
    store = MemoryStore(db)
    pm = PersonalityManager(cfg.personalities_dir, "seris")
    pm.load()
    client = LiteRouterClient(cfg)
    extractor = MemoryExtractor(client, store, cfg)
    convo = ConversationService(cfg, client, store, pm, extractor)
    author = SimpleNamespace(id=42, name="alex", display_name="Alex")

    provider.responses.append((200, _ok("Seris: A cat! What's their name?"), {}))
    r = await convo.respond(author=author, guild=None, channel_id=1, text="I adopted a cat named Miso")
    assert r.text == "A cat! What's their name?"
    assert r.scope == "dm:42"

    # Run extraction directly (normally scheduled in the background).
    extraction = {"memories": [
        {"kind": "personal", "content": "Alex adopted a cat named Miso.", "importance": 4},
        {"kind": "topic", "content": "Alex said hi.", "importance": 1},
    ], "relationship": "New friend who loves animals."}
    provider.responses.append((200, _ok(json.dumps(extraction)), {}))
    saved = await extractor.extract(42, "Alex", "dm:42", "Seris", private=True)
    assert saved == 1  # low-importance item skipped
    mems = await store.list_memories(42)
    assert mems[0].content == "Alex adopted a cat named Miso." and mems[0].private
    assert (await store.get_user(42))["relationship"] == "New friend who loves animals."

    # Next turn: the memory and history are injected into the prompt.
    provider.responses.append((200, _ok("How's Miso settling in?"), {}))
    await convo.respond(author=author, guild=None, channel_id=1, text="my cat is being weird today")
    sent = provider.requests[-1]["body"]["messages"]
    assert "Miso" in sent[0]["content"]
    assert any(m["content"] == "A cat! What's their name?" for m in sent if m["role"] == "assistant")
    await client.close()
    await db.close()
