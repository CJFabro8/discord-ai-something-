"""Optional web control panel for Seris (phone-friendly).

Starts only when CONTROL_PANEL_TOKEN is set (it's the password) and a port is
available: CONTROL_PANEL_PORT, or the PORT / SERVER_PORT variable many hosts
provide. Open http://<your host>:<port>/ in a browser and enter the token.

Whether the panel is reachable from the internet depends on your host exposing
that port; check your FadeHost panel for an allocated port/address.
"""

from __future__ import annotations

import hmac
import logging
import time
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import web

from bot.ai import AIError
from bot.control import ControlError

if TYPE_CHECKING:
    from bot.client import SerisBot

log = logging.getLogger(__name__)


def _authorized(request: web.Request, token: str) -> bool:
    supplied = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    return bool(supplied) and hmac.compare_digest(supplied.encode(), token.encode())


MAX_FAILURES = 8          # wrong tokens allowed per IP...
FAILURE_WINDOW = 600.0    # ...per 10 minutes, then locked out for the rest of the window


def create_app(bot: "SerisBot", token: str) -> web.Application:
    control = bot.control
    failures: dict[str, list[float]] = {}

    def _client_ip(request: web.Request) -> str:
        forwarded = request.headers.get("X-Forwarded-For", "")
        return (forwarded.split(",")[0].strip() if forwarded else request.remote) or "?"

    @web.middleware
    async def auth(request: web.Request, handler):
        if request.path.startswith("/api/"):
            ip = _client_ip(request)
            now = time.monotonic()
            recent = [t for t in failures.get(ip, []) if now - t < FAILURE_WINDOW]
            if len(recent) >= MAX_FAILURES:
                return web.json_response({"error": "too many wrong tokens; try again later"}, status=429)
            if not _authorized(request, token):
                recent.append(now)
                failures[ip] = recent
                if len(failures) > 1000:  # don't grow forever
                    failures.clear()
                log.warning("Control panel: wrong token from %s (%d/%d)", ip, len(recent), MAX_FAILURES)
                return web.json_response({"error": "wrong token"}, status=401)
            failures.pop(ip, None)
        return await handler(request)

    async def healthz(_: web.Request) -> web.Response:
        ready = bot.is_ready() if hasattr(bot, "is_ready") else True
        return web.json_response({"ok": True, "discord": "connected" if ready else "connecting"})

    async def index(_: web.Request) -> web.Response:
        return web.Response(text=PAGE, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def avatar(_: web.Request) -> web.Response:
        return web.FileResponse(STATIC / "avatar.webp", headers={"Cache-Control": "max-age=86400"})

    async def state(_: web.Request) -> web.Response:
        return web.json_response(await control.state())

    async def history(request: web.Request) -> web.Response:
        try:
            channel_id = int(request.query.get("channel_id", ""))
        except ValueError:
            return web.json_response({"error": "pick a channel"}, status=400)
        return web.json_response({"messages": await control.history(channel_id)})

    async def rp_state(_: web.Request) -> web.Response:
        try:
            return web.json_response(await control.rp_state())
        except ControlError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def rp_presets(_: web.Request) -> web.Response:
        try:
            return web.json_response(await control.rp_presets())
        except ControlError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def rp_models(_: web.Request) -> web.Response:
        try:
            return web.json_response(await control.rp_models())
        except ControlError as exc:
            return web.json_response({"error": str(exc)}, status=400)

    async def rp_action(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except ValueError:
            return web.json_response({"error": "bad request"}, status=400)
        kind = request.match_info["kind"]
        try:
            if kind == "send":
                return web.json_response({"ok": True, "reply": await control.rp_send(str(data.get("text", "")))})
            if kind == "scene":
                return web.json_response({"ok": True, "message": await control.rp_set_scene(str(data.get("scenario", "")))})
            if kind == "end":
                return web.json_response({"ok": True, "message": await control.rp_end()})
            if kind == "retry":
                return web.json_response({"ok": True, "reply": await control.rp_retry()})
            if kind == "continue":
                return web.json_response({"ok": True, "reply": await control.rp_continue()})
            if kind == "preset":
                return web.json_response({"ok": True, "message": await control.rp_preset_action(data)})
            if kind == "model":
                return web.json_response({"ok": True, "message": await control.rp_set_model(str(data.get("name", "")))})
            if kind == "discard":
                return web.json_response({"ok": True, "message": await control.rp_discard()})
            if kind == "delete":
                return web.json_response({"ok": True, "message": await control.rp_delete_saved(int(data.get("id", 0)))})
        except (ControlError, AIError) as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            log.exception("Hangout action %s failed", kind)
            return web.json_response({"error": f"failed: {type(exc).__name__}"}, status=500)
        return web.json_response({"error": "unknown action"}, status=404)

    async def action(request: web.Request) -> web.Response:
        try:
            data = await request.json()
        except ValueError:
            return web.json_response({"error": "bad request"}, status=400)
        kind = request.match_info["kind"]
        text = str(data.get("text", ""))[:4000]
        try:
            channel_id = int(data["channel_id"]) if data.get("channel_id") else None
            guild_id = int(data["guild_id"]) if data.get("guild_id") else None
            if kind == "say":
                if channel_id is None:
                    raise ControlError("Pick a text channel.")
                msg = await control.say(channel_id, text, also_speak=bool(data.get("also_speak")))
            elif kind == "speak":
                msg = await control.speak(text, guild_id)
            elif kind == "voicemsg":
                if channel_id is None:
                    raise ControlError("Pick a text channel.")
                msg = await control.voice_message(channel_id, text)
            elif kind == "ask":
                if channel_id is None:
                    raise ControlError("Pick a text channel.")
                owner_id = next(iter(bot.settings.control_user_ids), None)
                owner = bot.get_user(owner_id) or await bot.fetch_user(owner_id) if owner_id else None
                if owner is None:
                    raise ControlError("No controller user configured.")
                msg = await control.ask(channel_id, text, owner)
            elif kind == "join":
                vid = data.get("voice_channel_id")
                if not vid:
                    raise ControlError("Pick a voice channel.")
                msg = await control.join(int(vid))
            elif kind == "leave":
                msg = await control.leave(guild_id)
            elif kind == "toggle":
                msg = await control.toggle(str(data.get("name")), bool(data.get("value")), guild_id)
            elif kind == "personality":
                if guild_id is None:
                    raise ControlError("Pick a server.")
                msg = await control.set_personality(guild_id, str(data.get("key", "")))
            elif kind == "stop":
                guild = bot.get_guild(guild_id) if guild_id else None
                if guild:
                    await bot.voice.stop_speaking(guild)
                msg = "Stopped talking."
            else:
                return web.json_response({"error": "unknown action"}, status=404)
        except ControlError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except Exception as exc:
            log.exception("Control panel action %s failed", kind)
            return web.json_response({"error": f"failed: {type(exc).__name__}"}, status=500)
        return web.json_response({"ok": True, "message": msg})

    app = web.Application(middlewares=[auth], client_max_size=64 * 1024)
    app.router.add_get("/", index)
    app.router.add_get("/avatar.webp", avatar)
    app.router.add_get("/healthz", healthz)
    app.router.add_get("/api/state", state)
    app.router.add_get("/api/history", history)
    app.router.add_get("/api/rp", rp_state)
    app.router.add_get("/api/rp/models", rp_models)
    app.router.add_get("/api/rp/presets", rp_presets)
    app.router.add_post("/api/rp/{kind}", rp_action)
    app.router.add_post("/api/{kind}", action)
    return app


async def start_panel(bot: "SerisBot", token: str, port: int) -> web.AppRunner:
    runner = web.AppRunner(create_app(bot, token), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log.info("Control panel listening on port %s", port)
    return runner


STATIC = Path(__file__).resolve().parent / "static"
PAGE = (STATIC / "panel.html").read_text(encoding="utf-8")
