"""Request cooldown: Seris finishes speaking before taking the next voice request."""

import asyncio
import time
from types import SimpleNamespace

from bot.listen import UtteranceCollector, VoiceListener
from bot.voice import GuildVoiceState, SpeechJob, VoiceManager
from tests.test_listen import ME, tone


def _vm(tmp_path):
    vm = VoiceManager(client=None, tts=None, temp_dir=tmp_path)
    vm._states[1] = GuildVoiceState(guild_id=1, text_channel_id=5)
    return vm


async def test_busy_while_replying_speaking_and_during_cooldown(tmp_path):
    vm = _vm(tmp_path)
    assert not vm.is_busy(1, cooldown=1.0)
    vm.begin_reply(1)
    assert vm.is_busy(1)  # still generating
    vm.end_reply(1)
    assert vm.is_busy(1, cooldown=1.0) and not vm.is_busy(1, cooldown=0)  # just finished -> cooldown
    vm._states[1].finished_at = time.monotonic() - 5
    assert not vm.is_busy(1, cooldown=1.0)
    vm._states[1].queue.put_nowait(SpeechJob(text="hi", voice_id=None))
    assert vm.is_busy(1)  # speech queued
    vm._states[1].queue.get_nowait()
    vm._states[1].speaking = True
    assert vm.is_busy(1)  # talking
    vm._job_finished(1)
    assert not vm._states[1].speaking and vm.is_busy(1, cooldown=1.0)


def test_collector_discard():
    c = UtteranceCollector(silence_seconds=1, min_speech_seconds=0.5, max_seconds=25, threshold=350)
    for i in range(50):
        c.add(ME, tone(), now=i * 0.02)
    assert c.discard_all() and c._buffers == {}
    assert not c.discard_all()


async def test_listener_drops_speech_while_busy(monkeypatch):
    vl = VoiceListener(None, frozenset({ME}))
    busy = {"v": True}
    vl.is_busy = lambda gid: busy["v"]
    handled = []

    async def fake_handle(guild, user_id, pcm):
        handled.append(user_id)

    monkeypatch.setattr(vl, "_handle", fake_handle)
    c = UtteranceCollector(silence_seconds=0.3, min_speech_seconds=0.1, max_seconds=25, threshold=350)
    guild = SimpleNamespace(id=1)
    task = asyncio.create_task(vl._watch(guild, c))
    for _ in range(20):
        c.add(ME, tone())
    await asyncio.sleep(0.6)
    assert handled == []  # talked over her -> dropped
    busy["v"] = False
    for _ in range(20):
        c.add(ME, tone())
    await asyncio.sleep(0.8)
    task.cancel()
    assert handled == [ME]  # once she's done, the next request goes through
