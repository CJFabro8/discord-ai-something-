"""Voice messages, songs and sound effects."""

import base64
import json
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from aiohttp import web

from bot import media
from bot.media import (
    ElevenLabsMedia, MediaError, compute_waveform, detect_media_request, make_voice_clip,
    requested_seconds, send_voice_message,
)


@pytest.mark.parametrize("text,kind", [
    ("make a song about my cat", "song"),
    ("can you write me a lofi beat", "song"),
    ("sing me something", "song"),
    ("make a sound effect of a door creaking", "sfx"),
    ("send me a voice message", "voice"),
    ("send a vm saying goodnight", "voice"),
    ("let me hear your voice", "voice"),
    ("what's your favourite song", None),
    ("the sound of silence is a good movie", None),
    ("hello", None),
])
def test_detect(text, kind):
    assert detect_media_request(text) == kind


def test_requested_seconds():
    assert requested_seconds("a 45 second song", 30, 10, 120) == 45
    assert requested_seconds("2 minute song", 30, 10, 120) == 120
    assert requested_seconds("5 min song", 30, 10, 120) == 120
    assert requested_seconds("a song", 30, 10, 120) == 30


def test_waveform():
    import struct

    pcm = b"".join(struct.pack("<h", (i % 100) * 300) for i in range(8000))
    wf = compute_waveform(pcm)
    assert len(wf) == 256 and max(wf) == 255


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg missing")
async def test_voice_clip_and_send(tmp_path):
    mp3 = tmp_path / "a.mp3"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=300:duration=2", str(mp3)], check=True)
    clip = await make_voice_clip("ffmpeg", mp3)
    assert clip.ogg[:4] == b"OggS" and 1.8 < clip.duration < 2.3
    assert 0 < len(base64.b64decode(clip.waveform_b64)) <= 256

    sent = {}

    async def request(route, *, files=None, form=None):
        sent["path"] = route.path
        sent["form"] = form

    client = SimpleNamespace(http=SimpleNamespace(request=request))
    await send_voice_message(client, 123, clip, reply_to=456)
    payload = json.loads(sent["form"][0]["value"])
    assert sent["path"] == "/channels/{channel_id}/messages"
    assert payload["flags"] == 1 << 13
    assert payload["attachments"][0]["duration_secs"] == clip.duration
    assert payload["message_reference"]["message_id"] == 456
    assert sent["form"][1]["name"] == "files[0]" and sent["form"][1]["content_type"] == "audio/ogg"


@pytest.fixture
async def fake_eleven(monkeypatch):
    seen = []

    async def music(request):
        body = await request.json()
        seen.append(("music", body))
        if "taylor swift" in body["prompt"].lower():
            return web.json_response({"detail": {"status": "bad_prompt", "message": "Prompt references an artist.",
                                                 "data": {"prompt_suggestion": "an upbeat pop song"}}}, status=400)
        return web.Response(body=b"ID3song", content_type="audio/mpeg")

    async def sfx(request):
        seen.append(("sfx", await request.json()))
        return web.json_response({"detail": {"status": "payment_required", "message": "upgrade your subscription"}}, status=402)

    app = web.Application()
    app.router.add_post("/v1/music", music)
    app.router.add_post("/v1/sound-generation", sfx)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    monkeypatch.setattr(media, "API_ROOT", f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1")
    yield seen
    await runner.cleanup()


async def test_song_and_errors(fake_eleven, tmp_path):
    m = ElevenLabsMedia("key")
    out = await m.song("lofi song about rain", 30, tmp_path / "s.mp3")
    assert out.read_bytes() == b"ID3song"
    assert fake_eleven[0] == ("music", {"prompt": "lofi song about rain", "music_length_ms": 30000, "model_id": "music_v1"})
    with pytest.raises(MediaError, match="upbeat pop song"):
        await m.song("song like taylor swift", 30, tmp_path / "t.mp3")
    with pytest.raises(MediaError, match="plan"):
        await m.sound_effect("door creak", 3, tmp_path / "x.mp3")
    assert fake_eleven[-1][1]["duration_seconds"] == 3.0
    await m.close()
