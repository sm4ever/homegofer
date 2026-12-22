"""Passerelle « lien magique » : ouvre le navigateur connecté de HomeGofer depuis n'importe où, via le tunnel Cloudflare.

Deux ports :
- 8090 (réseau interne persoctl, bot seulement) : POST /issue -> jeton d'accès à usage unique (10 min) ;
  POST /close -> ferme tous les accès.
- 8080 (publié sur SERVER_IP:6081, relié à LOGIN_PUBLIC_URL par un tunnel, derrière Cloudflare Access) :
  GET  /h/<jeton>       -> valide le jeton (une seule fois), pose un cookie de session, redirige vers la page ;
  GET  /s/              -> page plein écran (noVNC) ; GET /s/cle -> mot de passe VNC (session requise) ;
  GET  /s/novnc/...     -> fichiers de noVNC ; WS /s/ws -> flux de l'écran ; POST /s/fini -> ferme l'accès.
  Tout le reste, et tout en dehors d'un passage de main actif : 404.
Le jeton et le mot de passe ne sont jamais journalisés ; chaque ouverture envoie une alerte ntfy.
"""
import asyncio
import logging
import os
import secrets
import time

import aiohttp
from aiohttp import WSMsgType, web

logging.basicConfig(level=logging.INFO, format="%(asctime)s gateway %(levelname)s %(message)s")
log = logging.getLogger("gateway")

PERSO = os.environ.get("BROWSER_PERSO_URL", "http://browser-perso:8000")
NOVNC = os.environ.get("NOVNC_URL", "http://browser-perso:6080")
NTFY = os.environ.get("NTFY_URL", "http://localhost:8095/homegofer")
NTFY_TOKEN_FILE = os.environ.get("NTFY_TOKEN_FILE", "/run/secrets/ntfy_token_gateway")
VNC_PASSWORD_FILE = os.environ.get("VNC_PASSWORD_FILE", "/run/secrets/browser_vnc_password")
TOKEN_TTL = 600        # lien valable 10 minutes, une seule ouverture
SESSION_TTL = 1800     # session ouverte au plus 30 minutes
COOKIE = "homegofer_h"

tokens: dict[str, dict] = {}     # jeton -> {"exp", "reason"}
sessions: dict[str, dict] = {}   # cookie -> {"exp", "reason"}
PAGE = open(os.path.join(os.path.dirname(__file__), "page.html"), encoding="utf-8").read()


def not_found() -> web.Response:
    return web.Response(status=404, text="404")


EXPIRED = ("<!DOCTYPE html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
           "<body style='background:#111;color:#eee;font:17px system-ui;display:flex;align-items:center;"
           "justify-content:center;height:100vh;margin:0;text-align:center;padding:20px'>"
           "<div>⌛ Ce lien a expiré ou a déjà servi.<br><br>Relance <b>/connexion</b> (ou /navigateur) dans Telegram "
           "pour en recevoir un nouveau.</div>")


def expired_or_404(request) -> web.Response:
    """Page claire seulement pour un visiteur déjà authentifié par Cloudflare Access ; sinon 404 nu."""
    if request.headers.get("Cf-Access-Authenticated-User-Email"):
        return web.Response(status=410, text=EXPIRED, content_type="text/html", headers={"Cache-Control": "no-store"})
    return not_found()


async def handoff_active(app) -> bool:
    try:
        async with app["http"].post(f"{PERSO}/act", json={"action": "status"}) as r:
            return bool((await r.json(content_type=None)).get("handoff"))
    except Exception:
        return False


def session_of(request) -> dict | None:
    s = sessions.get(request.cookies.get(COOKIE, ""))
    if s and s["exp"] > time.time():
        return s
    return None


async def notify(app, text: str) -> None:
    try:
        headers = {"Priority": "high", "Tags": "warning"}
        try:
            headers["Authorization"] = "Bearer " + open(NTFY_TOKEN_FILE).read().strip()
        except OSError:
            pass
        async with app["http"].post(NTFY, data=text.encode(), params={"title": "HomeGofer : navigateur ouvert"},
                                    headers=headers) as r:
            await r.read()
            if r.status >= 300:
                log.warning("alerte ntfy refusée (%s)", r.status)
    except Exception as exc:
        log.warning("alerte ntfy impossible : %s", type(exc).__name__)


# ---------- port interne (bot) ----------

async def issue(request: web.Request) -> web.Response:
    body = await request.json()
    now = time.time()
    for d in (tokens, sessions):
        for k in [k for k, v in d.items() if v["exp"] < now]:
            d.pop(k, None)
    t = secrets.token_urlsafe(24)
    tokens[t] = {"exp": now + TOKEN_TTL, "reason": str(body.get("reason", ""))[:80]}
    return web.json_response({"token": t, "ttl": TOKEN_TTL})


async def close_all(_: web.Request) -> web.Response:
    tokens.clear()
    sessions.clear()
    return web.json_response({"ok": True})


# ---------- port public (tunnel) ----------

@web.middleware
async def guard(request: web.Request, handler):
    """En dehors d'un passage de main actif, tout répond 404 : l'adresse ne révèle rien."""
    if not await handoff_active(request.app):
        if tokens or sessions:
            tokens.clear()
            sessions.clear()
        return expired_or_404(request)
    return await handler(request)


async def open_link(request: web.Request) -> web.Response:
    t = tokens.pop(request.match_info["token"], None)  # usage unique
    if not t or t["exp"] < time.time():
        if session_of(request):  # même navigateur qui rouvre le lien : on le renvoie sur sa session
            return web.HTTPFound("/s/")
        return expired_or_404(request)
    sid = secrets.token_urlsafe(32)
    sessions[sid] = {"exp": time.time() + SESSION_TTL, "reason": t["reason"]}
    who = request.headers.get("Cf-Access-Authenticated-User-Email", "?")
    ip = request.headers.get("Cf-Connecting-Ip", request.remote or "?")
    log.info("ouverture du navigateur (compte Access : %s)", "oui" if who != "?" else "non")
    asyncio.create_task(notify(request.app, f"Ouverture du navigateur de HomeGofer depuis {ip} ({who}). "
                                            "Si ce n'est pas toi, appuie sur « J'ai fini » dans Telegram."))
    resp = web.HTTPFound("/s/")
    resp.set_cookie(COOKIE, sid, max_age=SESSION_TTL, httponly=True, secure=True, samesite="Lax", path="/s/")
    return resp


async def page(request: web.Request) -> web.Response:
    if not session_of(request):
        return expired_or_404(request)
    return web.Response(text=PAGE, content_type="text/html",
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                 "X-Frame-Options": "DENY"})


async def key(request: web.Request) -> web.Response:
    s = session_of(request)
    if not s:
        return not_found()
    with open(VNC_PASSWORD_FILE, encoding="utf-8") as f:
        pw = f.read().strip()
    return web.json_response({"password": pw, "reason": s["reason"]}, headers={"Cache-Control": "no-store"})


async def novnc_static(request: web.Request) -> web.Response:
    if not session_of(request):
        return not_found()
    path = request.match_info["path"]
    if ".." in path or not path.startswith(("core/", "vendor/")):
        return not_found()
    async with request.app["http"].get(f"{NOVNC}/{path}") as r:
        if r.status != 200:
            return not_found()
        return web.Response(body=await r.read(), content_type=r.content_type or "application/javascript",
                            headers={"Cache-Control": "private, max-age=3600"})


async def ws_proxy(request: web.Request) -> web.StreamResponse:
    if not session_of(request):
        return not_found()
    client = web.WebSocketResponse(protocols=("binary",), max_msg_size=0)
    await client.prepare(request)
    async with request.app["http"].ws_connect(f"{NOVNC.replace('http', 'ws', 1)}/websockify",
                                               protocols=("binary",), max_msg_size=0) as upstream:
        async def pump(src, dst):
            async for m in src:
                if m.type == WSMsgType.BINARY:
                    await dst.send_bytes(m.data)
                elif m.type == WSMsgType.TEXT:
                    await dst.send_str(m.data)
                else:
                    break
        await asyncio.wait([asyncio.create_task(pump(client, upstream)), asyncio.create_task(pump(upstream, client))],
                           return_when=asyncio.FIRST_COMPLETED)
    await client.close()
    return client


async def done(request: web.Request) -> web.Response:
    if not session_of(request):
        return not_found()
    tokens.clear()
    sessions.clear()
    log.info("accès fermé depuis la page")
    return web.json_response({"ok": True})


async def on_startup(app: web.Application) -> None:
    app["http"] = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=10))


async def on_cleanup(app: web.Application) -> None:
    await app["http"].close()


async def main() -> None:
    public = web.Application(middlewares=[guard])
    public.add_routes([web.get("/h/{token}", open_link), web.get("/s/", page), web.get("/s/cle", key),
                       web.get("/s/novnc/{path:.*}", novnc_static), web.get("/s/ws", ws_proxy),
                       web.post("/s/fini", done)])
    internal = web.Application()
    internal.add_routes([web.post("/issue", issue), web.post("/close", close_all)])
    for app in (public, internal):
        app.on_startup.append(on_startup)
        app.on_cleanup.append(on_cleanup)
    r1, r2 = web.AppRunner(public, access_log=None), web.AppRunner(internal, access_log=None)
    await r1.setup()
    await r2.setup()
    await web.TCPSite(r1, "0.0.0.0", 8080).start()
    await web.TCPSite(r2, "0.0.0.0", 8090).start()
    log.info("passerelle prête (public 8080, interne 8090)")
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
