"""The DAVE transition fix signals davey to prepare/execute key transitions."""

import struct
from types import SimpleNamespace

from discord.gateway import DiscordVoiceWebSocket

from bot import dave_fix


class FakeSession:
    def __init__(self):
        self.calls = []
        self.ready = False

    def prepare_transition(self, tid, version):
        self.calls.append(("prepare", tid, version))

    def execute_transition(self, tid):
        self.calls.append(("execute", tid))
        self.ready = True
        return True


async def test_transitions_are_signalled(monkeypatch):
    async def fake_json(self, msg):
        if msg["op"] == DiscordVoiceWebSocket.DAVE_EXECUTE_TRANSITION:
            self._connection.dave_pending_transitions.pop(msg["d"]["transition_id"], None)

    async def fake_binary(self, msg):
        tid = struct.unpack_from(">H", msg, 3)[0]
        if tid != 0 and msg[5:] != b"bad":
            self._connection.dave_pending_transitions[tid] = 1

    monkeypatch.setattr(DiscordVoiceWebSocket, "received_message", fake_json)
    monkeypatch.setattr(DiscordVoiceWebSocket, "received_binary_message", fake_binary)
    monkeypatch.setattr(dave_fix, "_installed", False)
    assert dave_fix.install()

    session = FakeSession()
    ws = object.__new__(DiscordVoiceWebSocket)
    ws._connection = SimpleNamespace(dave_session=session, dave_protocol_version=1, dave_pending_transitions={})

    def binary(op, tid, body=b"commit"):
        return struct.pack(">H", 1) + bytes([op]) + struct.pack(">H", tid) + body

    # Initial welcome (transition 0): prepare and execute immediately -> session ready.
    await ws.received_binary_message(binary(DiscordVoiceWebSocket.MLS_WELCOME, 0))
    assert session.calls == [("prepare", 0, 1), ("execute", 0)] and session.ready
    # Later commit (transition 5): prepare now, execute when the server says so.
    session.calls.clear()
    await ws.received_binary_message(binary(DiscordVoiceWebSocket.MLS_ANNOUNCE_COMMIT_TRANSITION, 5))
    assert session.calls == [("prepare", 5, 1)]
    await ws.received_message({"op": DiscordVoiceWebSocket.DAVE_EXECUTE_TRANSITION, "d": {"transition_id": 5}})
    assert session.calls[-1] == ("execute", 5)
    # A failed commit (not recorded by discord.py) is not prepared.
    session.calls.clear()
    await ws.received_binary_message(binary(DiscordVoiceWebSocket.MLS_ANNOUNCE_COMMIT_TRANSITION, 6, b"bad"))
    assert session.calls == []
    # Protocol transition (op 21) with id 0 executes right away.
    await ws.received_message({"op": DiscordVoiceWebSocket.DAVE_PREPARE_TRANSITION, "d": {"transition_id": 0, "protocol_version": 1}})
    assert session.calls == [("prepare", 0, 1), ("execute", 0)]
