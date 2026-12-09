"""Complete discord.py 2.7's DAVE (end-to-end voice encryption) key transitions.

discord.py 2.7.1 joins the DAVE MLS group (processes commits/welcomes and tracks
transition IDs) but never tells the ``davey`` session to *prepare* and *execute*
the transitions. Its own code says: "In the future, the session should be
signaled too". Without that, the session never installs the decryption keys
(``session.ready`` stays False), so receiving other people's encrypted audio
fails. Sending still works because Discord tolerates unencrypted frames for a
while.

This module wraps the voice websocket handlers to make those two calls, exactly
as the davey docs describe:

* after a successful MLS commit/welcome  -> ``prepare_transition(id, version)``
  (and ``execute_transition(0)`` immediately for transition id 0)
* on DAVE_PREPARE_TRANSITION (op 21)     -> ``prepare_transition`` (execute if id 0)
* on DAVE_EXECUTE_TRANSITION (op 22)     -> ``execute_transition(id)``

It is installed once at startup and is a no-op if a future discord.py version
already does this (detected by ``prepare_transition`` being referenced).
"""

from __future__ import annotations

import inspect
import logging
import struct

log = logging.getLogger(__name__)

_installed = False


def _session_call(state, method: str, *args) -> None:
    session = getattr(state, "dave_session", None)
    if session is None:
        return
    try:
        result = getattr(session, method)(*args)
        log.debug("DAVE %s%s -> %s (ready=%s)", method, args, result, getattr(session, "ready", "?"))
    except Exception as exc:
        log.warning("DAVE %s%s failed: %r", method, args, exc)


def install() -> bool:
    """Patch discord.py's voice websocket. Returns True if the patch is active."""
    global _installed
    if _installed:
        return True
    try:
        from discord.gateway import DiscordVoiceWebSocket
        import discord.voice_state as voice_state_mod
    except Exception:  # pragma: no cover
        return False

    if "prepare_transition" in inspect.getsource(voice_state_mod) or "prepare_transition" in inspect.getsource(
        DiscordVoiceWebSocket
    ):
        log.info("discord.py already signals DAVE transitions; no fix needed")
        _installed = True
        return True

    original_json = DiscordVoiceWebSocket.received_message
    original_binary = DiscordVoiceWebSocket.received_binary_message

    async def received_message(self, msg):  # JSON opcodes
        op = msg.get("op")
        data = msg.get("d") or {}
        state = self._connection
        # discord.py pops pending transitions inside its handler, so read what we need first.
        await original_json(self, msg)
        if getattr(state, "dave_session", None) is None:
            return
        if op == self.DAVE_PREPARE_TRANSITION:
            tid, version = data.get("transition_id"), data.get("protocol_version")
            if tid is not None and version is not None:
                _session_call(state, "prepare_transition", tid, version)
                if tid == 0:
                    _session_call(state, "execute_transition", 0)
        elif op == self.DAVE_EXECUTE_TRANSITION:
            tid = data.get("transition_id")
            if tid is not None:
                _session_call(state, "execute_transition", tid)

    async def received_binary_message(self, msg: bytes):  # MLS opcodes
        state = self._connection
        op = msg[2] if len(msg) > 2 else None
        session_before = getattr(state, "dave_session", None)
        await original_binary(self, msg)
        session = getattr(state, "dave_session", None)
        if session is None or session is not session_before:
            return
        if op in (self.MLS_ANNOUNCE_COMMIT_TRANSITION, self.MLS_WELCOME) and len(msg) >= 5:
            tid = struct.unpack_from(">H", msg, 3)[0]
            # discord.py records non-zero transitions as pending only when processing succeeded.
            if tid != 0 and tid not in getattr(state, "dave_pending_transitions", {}):
                return
            _session_call(state, "prepare_transition", tid, state.dave_protocol_version)
            if tid == 0:
                _session_call(state, "execute_transition", 0)

    DiscordVoiceWebSocket.received_message = received_message  # type: ignore[method-assign]
    DiscordVoiceWebSocket.received_binary_message = received_binary_message  # type: ignore[method-assign]
    _installed = True
    log.info("Installed DAVE transition fix for voice receive")
    return True
