import shutil
import subprocess

import pytest
from aiohttp import web

from bot.tts import chunk_text, clean_for_speech, limit_text
from bot.tts import elevenlabs as el


def test_clean_for_speech():
    out = clean_for_speech("**Hey** <@123> check https://x.y/z :) <:wave:123> 😀\n```py\ncode\n```")
    assert "**" not in out and "<@" not in out and "https" not in out and "code\n" not in out
    assert "a link" in out


def test_chunking_and_limits():
    text = " ".join(f"Sentence number {i} is here." for i in range(60))
    chunks = chunk_text(text, 120)
    assert all(len(c) <= 120 for c in chunks)
    assert " ".join(chunks).replace("  ", " ") == text
    assert chunk_text("x" * 500, 100) and all(len(c) <= 100 for c in chunk_text("x" * 500, 100))
    trimmed, cut = limit_text(text, 200)
    assert cut and len(trimmed) <= 200 and trimmed.endswith(".")


@pytest.fixture
async def fake_eleven(monkeypatch):
    calls = []

    async def tts(request):
        calls.append((request.match_info["voice"], request.headers.get("xi-api-key"), await request.json()))
        if request.match_info["voice"] == "missing":
            return web.json_response({"detail": {"status": "voice_not_found"}}, status=404)
        return web.Response(body=b"ID3fakeaudio" * 100, content_type="audio/mpeg")

    async def voices(request):
        return web.json_response({"voices": [{"voice_id": "v1", "name": "Rachel", "labels": {"gender": "female"}}]})

    app = web.Application()
    app.router.add_post("/v1/text-to-speech/{voice}/stream", tts)
    app.router.add_get("/v1/voices", voices)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    monkeypatch.setattr(el, "API_ROOT", f"http://127.0.0.1:{port}/v1")
    yield calls
    await runner.cleanup()


async def test_elevenlabs_synthesize_and_errors(fake_eleven, tmp_path):
    from bot.tts.base import TTSError

    tts = el.ElevenLabsTTS("el-key", "default-voice")
    out = await tts.synthesize("hello", tmp_path / "a.mp3")
    assert out.read_bytes().startswith(b"ID3")
    assert fake_eleven[0][0] == "default-voice" and fake_eleven[0][1] == "el-key"
    with pytest.raises(TTSError, match="voice"):
        await tts.synthesize("hello", tmp_path / "b.mp3", voice_id="missing")
    assert await tts.list_voices() == [("v1", "Rachel (female)")]
    await tts.close()


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")
def test_ffmpeg_opus_source_decodes_mp3(tmp_path):
    """The exact audio source used for voice playback can read an MP3 into Opus packets."""
    import discord

    mp3 = tmp_path / "tone.mp3"
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-q:a", "5", str(mp3)],
        check=True,
    )
    source = discord.FFmpegOpusAudio(str(mp3), options="-vn")
    packets = [source.read() for _ in range(10)]
    source.cleanup()
    assert all(packets) and source.is_opus()


async def test_voice_manager_reports_unavailable(tmp_path):
    from bot.voice import VoiceManager

    vm = VoiceManager(client=None, tts=None, temp_dir=tmp_path)
    assert not vm.available
    assert "ELEVENLABS" in vm.unavailable_reason()
    (tmp_path / "seris-old.mp3").write_bytes(b"x")
    assert vm.cleanup_temp_files(max_age=0) == 1
