"""Voice connection flags, voice receive (DAVE + Opus), end-of-speech detection and speech-to-text."""

import io
import math
import struct
import wave
from types import SimpleNamespace

import discord
import pytest
from aiohttp import web

from bot import stt as stt_mod
from bot.listen import HAS_VOICE_RECV, ListenSink, UtteranceCollector, VoiceListener, pcm_to_wav_16k_mono
from bot.voice import VoiceManager

ME = 889978165055873134
OTHER = 42
FRAME = 960 * 2 * 2  # 20 ms of 48 kHz stereo s16


def tone(loud=True):
    amp = 8000 if loud else 20
    samples = [int(amp * math.sin(2 * math.pi * 440 * i / 48000)) for i in range(960)]
    return b"".join(struct.pack("<hh", s, s) for s in samples)


def test_collector_end_of_speech():
    c = UtteranceCollector(silence_seconds=1.0, min_speech_seconds=0.5, max_seconds=25, threshold=350)
    for i in range(10):
        c.add(ME, tone(False), now=i * 0.02)  # background noise never starts an utterance
    assert c.pop_finished(now=5) == []
    for i in range(50):  # 1 s of speech
        c.add(ME, tone(), now=10 + i * 0.02)
    assert c.pop_finished(now=10.5) == []  # still talking
    done = c.pop_finished(now=12.5)  # >1 s of silence
    assert len(done) == 1 and done[0][0] == ME and len(done[0][1]) == 50 * FRAME


def test_collector_drops_blips_and_caps_length():
    c = UtteranceCollector(silence_seconds=1.0, min_speech_seconds=0.5, max_seconds=2, threshold=350)
    for i in range(5):  # 0.1 s cough
        c.add(ME, tone(), now=i * 0.02)
    assert c.pop_finished(now=3) == []
    for i in range(120):  # 2.4 s of nonstop talking -> cut at max length
        c.add(ME, tone(), now=10 + i * 0.02)
    assert len(c.pop_finished(now=12.4)) == 1


def test_wav_conversion():
    wav = pcm_to_wav_16k_mono(tone() * 50)
    with wave.open(io.BytesIO(wav)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)
        assert abs(w.getnframes() - 16000) < 50


@pytest.mark.skipif(not HAS_VOICE_RECV, reason="voice receive not installed")
def test_sink_filters_users_decrypts_dave_and_decodes():
    discord.opus._load_default()
    enc = discord.opus.Encoder()
    opus = enc.encode(tone(), 960)
    c = UtteranceCollector(silence_seconds=1.0, min_speech_seconds=0.1, max_seconds=25, threshold=350)
    sink = ListenSink(frozenset({ME}), c)

    class FakeDave:
        ready = True

        def decrypt(self, user_id, media_type, packet):
            assert packet.endswith(b"\xfa\xfa")
            return packet[:-2]

    sink._voice_client = SimpleNamespace(_connection=SimpleNamespace(dave_session=FakeDave()))
    data = lambda payload: SimpleNamespace(packet=SimpleNamespace(sequence=1), opus=payload)  # noqa: E731
    sink.write(SimpleNamespace(id=OTHER), data(opus + b"\xfa\xfa"))  # not allowed: ignored
    sink.write(SimpleNamespace(id=ME), data(b"\xf8\xff\xfe"))  # Discord silence frame: ignored
    assert c._buffers == {}
    for _ in range(10):
        sink.write(SimpleNamespace(id=ME), data(opus + b"\xfa\xfa"))  # DAVE-encrypted frames
    assert c._buffers[ME].voiced_frames >= 8


def test_transcript_filtering():
    vl = VoiceListener(None, frozenset({ME}))
    assert vl.accept("what's the torque on a hemi")
    assert not vl.accept("you") and not vl.accept("Thank you.") and not vl.accept("")
    vl.require_name = True
    assert not vl.accept("what's up") and vl.accept("Seris, what's up")


class FakeSTT:
    name = "fake"

    async def transcribe(self, wav):
        assert wav[:4] == b"RIFF"
        return "hey seris how's it going"

    async def close(self):
        pass


async def test_listener_hands_transcript_to_bot():
    vl = VoiceListener(FakeSTT(), frozenset({ME}))
    got = []

    async def handler(guild, member, text):
        got.append((member.id, text))

    vl.on_transcript = handler
    guild = SimpleNamespace(id=1, get_member=lambda uid: SimpleNamespace(id=uid))
    await vl._handle(guild, ME, tone() * 40)
    assert got == [(ME, "hey seris how's it going")]


async def test_join_is_not_deafened_and_uses_receive_client(tmp_path):
    calls = {}

    class FakeVC:
        channel = None

        def is_connected(self):
            return True

        def is_playing(self):
            return False

        def is_paused(self):
            return False

    guild = SimpleNamespace(id=7, voice_client=None, me=SimpleNamespace(voice=None))
    channel = SimpleNamespace(guild=guild, id=70, mention="#vc", permissions_for=lambda m: SimpleNamespace(connect=True, speak=True))

    async def connect(**kwargs):
        calls.update(kwargs)
        vc = FakeVC()
        vc.channel = channel
        return vc

    channel.connect = connect
    vl = VoiceListener(FakeSTT(), frozenset({ME}))
    vm = VoiceManager(client=None, tts=object(), temp_dir=tmp_path, listener=vl)
    vm.ffmpeg = "/usr/bin/ffmpeg"
    await vm.join(channel, 5)
    assert calls["self_deaf"] is False and calls["self_mute"] is False
    if vl.available:
        from discord.ext import voice_recv

        assert calls["cls"] is voice_recv.VoiceRecvClient
    vm._states[7].worker.cancel()


async def test_leave_stops_audio_and_disconnects(tmp_path):
    events = []

    class FakeVC(discord.VoiceClient):
        def __init__(self):
            pass

        def is_playing(self):
            return True

        def is_paused(self):
            return False

        def stop(self):
            events.append("stop")

        async def disconnect(self, *, force=False):
            events.append(("disconnect", force))

    guild = SimpleNamespace(id=8, voice_client=FakeVC())
    vm = VoiceManager(client=None, tts=None, temp_dir=tmp_path, listener=VoiceListener(None, frozenset()))
    assert await vm.leave(guild)
    assert events == ["stop", ("disconnect", True)]


@pytest.fixture
async def fake_scribe(monkeypatch):
    seen = {}

    async def handler(request):
        form = await request.post()
        seen["model"] = form["model_id"]
        seen["key"] = request.headers.get("xi-api-key")
        return web.json_response({"text": " hello there ", "language_code": "en"})

    app = web.Application()
    app.router.add_post("/v1/speech-to-text", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    monkeypatch.setattr(stt_mod.ElevenLabsSTT, "API_URL", f"http://127.0.0.1:{port}/v1/speech-to-text")
    yield seen
    await runner.cleanup()


async def test_elevenlabs_stt(fake_scribe):
    s = stt_mod.ElevenLabsSTT("el-key", "scribe_v1")
    assert await s.transcribe(pcm_to_wav_16k_mono(tone() * 10)) == "hello there"
    assert fake_scribe == {"model": "scribe_v1", "key": "el-key"}
    await s.close()


@pytest.mark.skipif(not HAS_VOICE_RECV, reason="voice receive not installed")
def test_sink_resolves_unknown_member_by_ssrc_and_counts():
    discord.opus._load_default()
    opus = discord.opus.Encoder().encode(tone(), 960)
    c = UtteranceCollector(silence_seconds=1.0, min_speech_seconds=0.1, max_seconds=25, threshold=350)
    sink = ListenSink(frozenset({ME}), c)
    sink._voice_client = SimpleNamespace(
        _connection=SimpleNamespace(dave_session=None), _get_id_from_ssrc=lambda ssrc: ME if ssrc == 1234 else None
    )
    sink.write(None, SimpleNamespace(packet=SimpleNamespace(ssrc=1234), opus=opus))  # member not cached
    sink.write(None, SimpleNamespace(packet=SimpleNamespace(ssrc=999), opus=opus))  # truly unknown
    assert sink.stats["decoded"] == 1 and sink.stats["unknown_user"] == 1 and sink.stats["loud"] == 1
    assert ME in c._buffers
