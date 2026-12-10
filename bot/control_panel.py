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
from typing import TYPE_CHECKING

from aiohttp import web

from bot.control import ControlError

if TYPE_CHECKING:
    from bot.client import SerisBot

log = logging.getLogger(__name__)


def _authorized(request: web.Request, token: str) -> bool:
    supplied = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    return bool(supplied) and hmac.compare_digest(supplied.encode(), token.encode())


def create_app(bot: "SerisBot", token: str) -> web.Application:
    control = bot.control

    @web.middleware
    async def auth(request: web.Request, handler):
        if request.path.startswith("/api/") and not _authorized(request, token):
            return web.json_response({"error": "wrong token"}, status=401)
        return await handler(request)

    async def index(_: web.Request) -> web.Response:
        return web.Response(text=PAGE, content_type="text/html", headers={"Cache-Control": "no-store"})

    async def state(_: web.Request) -> web.Response:
        return web.json_response(control.state())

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
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/{kind}", action)
    return app


async def start_panel(bot: "SerisBot", token: str, port: int) -> web.AppRunner:
    runner = web.AppRunner(create_app(bot, token), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    log.info("Control panel listening on port %s", port)
    return runner


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Seris control</title>
<style>
:root{color-scheme:dark;--bg:#111214;--card:#1c1d21;--line:#2c2e33;--text:#e8e8ea;--dim:#9a9ca3;--acc:#9b6bff;--bad:#ff6b6b}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:16px/1.4 -apple-system,system-ui,sans-serif;padding:16px;padding-bottom:40px}
h1{font-size:20px;margin:4px 0 14px}.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px;margin-bottom:14px}
label{display:block;color:var(--dim);font-size:13px;margin:10px 0 4px}select,textarea,input{width:100%;background:#0d0e10;color:var(--text);border:1px solid var(--line);border-radius:10px;padding:11px;font:inherit}
textarea{min-height:96px;resize:vertical}.row{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
button{flex:1 1 45%;background:#2a2c31;color:var(--text);border:0;border-radius:10px;padding:12px;font:inherit;font-weight:600}
button.primary{background:var(--acc);color:#fff}button:active{opacity:.7}.status{color:var(--dim);font-size:14px;min-height:20px;margin-top:10px}
.err{color:var(--bad)}.check{display:flex;align-items:center;gap:8px;color:var(--dim);font-size:14px;margin-top:10px}.check input{width:auto}
</style></head><body>
<h1>Seris control</h1>
<div class="card" id="login">
  <label for="token">Control panel token</label><input id="token" type="password" autocomplete="current-password">
  <div class="row"><button class="primary" onclick="saveToken()">Unlock</button></div>
</div>
<div id="panel" hidden>
  <div class="card">
    <label for="guild">Server</label><select id="guild" onchange="fill()"></select>
    <label for="channel">Text channel</label><select id="channel"></select>
    <div class="status" id="vcstate"></div>
  </div>
  <div class="card">
    <label for="text">What should Seris say?</label><textarea id="text" placeholder="type as Seris…"></textarea>
    <div class="check"><input type="checkbox" id="alsospeak" checked><span>Also say it out loud if she's in voice</span></div>
    <div class="row">
      <button class="primary" onclick="act('say')">Post as Seris</button>
      <button onclick="act('speak')">Say in voice</button>
      <button onclick="act('voicemsg')">Voice message</button>
      <button onclick="act('ask')">Let her write it</button>
    </div>
  </div>
  <div class="card">
    <label for="voice">Voice channel</label><select id="voice"></select>
    <div class="row"><button onclick="act('join')">Join</button><button onclick="act('leave')">Leave</button><button onclick="act('stop')">Stop talking</button></div>
  </div>
  <div class="status" id="status"></div>
</div>
<script>
let state=null;const $=id=>document.getElementById(id);
function tok(){return localStorage.getItem('seris_token')||''}
function saveToken(){localStorage.setItem('seris_token',$('token').value.trim());load()}
async function api(path,body){const r=await fetch(path,{method:body?'POST':'GET',headers:{'Authorization':'Bearer '+tok(),'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});
 const j=await r.json().catch(()=>({error:'bad response'}));if(r.status===401){$('login').hidden=false;$('panel').hidden=true}if(!r.ok)throw new Error(j.error||r.status);return j}
function opt(sel,items,keep){const old=keep?sel.value:null;sel.innerHTML='';for(const it of items){const o=document.createElement('option');o.value=it.id;o.textContent=it.name;sel.appendChild(o)}if(old)sel.value=old}
function fill(){const g=state.guilds.find(g=>g.id===$('guild').value)||state.guilds[0];if(!g)return;
 opt($('channel'),g.text_channels.map(c=>({id:c.id,name:'#'+c.name})),true);opt($('voice'),g.voice_channels.map(c=>({id:c.id,name:'🔊 '+c.name})),true);
 $('vcstate').textContent=g.connected_voice?('In voice: '+g.connected_voice):'Not in voice in this server';localStorage.setItem('seris_guild',g.id)}
async function load(){try{state=await api('/api/state');$('login').hidden=true;$('panel').hidden=false;
 opt($('guild'),state.guilds,true);const saved=localStorage.getItem('seris_guild');if(saved&&state.guilds.some(g=>g.id===saved))$('guild').value=saved;fill();
 if(state.maintenance)show('⚠️ Seris is in maintenance mode',true)}catch(e){show(e.message,true)}}
function show(m,bad){$('status').textContent=m;$('status').className='status'+(bad?' err':'')}
async function act(kind){const body={guild_id:$('guild').value,channel_id:$('channel').value,voice_channel_id:$('voice').value,text:$('text').value,also_speak:$('alsospeak').checked};
 if(['say','speak','voicemsg','ask'].includes(kind)&&!body.text.trim()){show('Type something first',true);return}
 show('…');try{const r=await api('/api/'+kind,body);show('✅ '+r.message);if(['say','speak','voicemsg','ask'].includes(kind))$('text').value='';if(['join','leave'].includes(kind))setTimeout(load,1500)}catch(e){show(e.message,true)}}
if(tok())load();
</script></body></html>
"""
