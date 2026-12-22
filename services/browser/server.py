"""Service navigateur HomeGofer : un Chromium piloté par HTTP. Ne contient aucune clé ni secret.

Une page par conversation (chat_id). Endpoints : POST /act {chat_id, action, ...}, GET /health.
"""
import asyncio
import base64
import ipaddress
import logging
import os
import socket
import time
from urllib.parse import urlparse

from aiohttp import web
from playwright.async_api import async_playwright, Error as PWError

logging.basicConfig(level=logging.INFO, format="%(asctime)s browser %(levelname)s %(message)s")
log = logging.getLogger("browser")

MAX_TEXT = int(os.environ.get("BROWSER_MAX_TEXT", "12000"))
IDLE_SECONDS = int(os.environ.get("BROWSER_IDLE_SECONDS", "900"))
TIMEOUT_MS = 20000
# Par défaut, interdit le réseau local (serveur, box, etc.) : le navigateur ne sort que vers Internet.
ALLOW_PRIVATE = os.environ.get("BROWSER_ALLOW_PRIVATE", "false").lower() == "true"


def check_url(url: str) -> str:
    if not urlparse(url).scheme:
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("seuls http et https sont autorisés")
    if not ALLOW_PRIVATE:
        for info in socket.getaddrinfo(parsed.hostname, None):
            ip = ipaddress.ip_address(info[4][0])
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                raise ValueError(f"adresse locale refusée ({parsed.hostname})")
    return url


class Browser:
    def __init__(self) -> None:
        self.pw = None
        self.browser = None
        self.sessions: dict[str, dict] = {}  # chat_id -> {"ctx", "page", "used"}
        self.lock = asyncio.Lock()

    async def start(self) -> None:
        self.pw = await async_playwright().start()
        self.browser = await self.pw.chromium.launch(args=["--disable-dev-shm-usage"],
                                                    executable_path=os.environ.get("BROWSER_EXECUTABLE") or None)

    async def page(self, chat_id: str):
        s = self.sessions.get(chat_id)
        if not s:
            ctx = await self.browser.new_context(locale="fr-FR", timezone_id="Europe/Paris",
                                                 viewport={"width": 1280, "height": 900}, accept_downloads=False)
            # Bloque aussi les requêtes secondaires (images, scripts…) vers le réseau local.
            if not ALLOW_PRIVATE:
                async def guard(route):
                    if route.request.url.startswith(("data:", "blob:")):
                        await route.continue_()
                        return
                    try:
                        await asyncio.to_thread(check_url, route.request.url)
                        await route.continue_()
                    except Exception:
                        await route.abort()
                await ctx.route("**/*", guard)
            s = {"ctx": ctx, "page": await ctx.new_page()}
            self.sessions[chat_id] = s
        s["used"] = time.time()
        return s["page"]

    async def close(self, chat_id: str) -> None:
        s = self.sessions.pop(chat_id, None)
        if s:
            await s["ctx"].close()

    async def reaper(self) -> None:
        while True:
            await asyncio.sleep(60)
            for cid, s in list(self.sessions.items()):
                if time.time() - s["used"] > IDLE_SECONDS:
                    log.info("fermeture de la session inactive %s", cid)
                    await self.close(cid)


async def snapshot(page) -> dict:
    text = await page.evaluate("() => document.body ? document.body.innerText : ''")
    links = await page.evaluate("""() => Array.from(document.querySelectorAll('a[href]')).slice(0, 40)
        .map(a => ({text: (a.innerText || '').trim().slice(0, 80), href: a.href})).filter(l => l.text)""")
    text = text.strip()
    truncated = len(text) > MAX_TEXT
    return {"url": page.url, "title": await page.title(), "text": text[:MAX_TEXT],
            "truncated": truncated, "links": links}


async def act(request: web.Request) -> web.Response:
    b: Browser = request.app["browser"]
    body = await request.json()
    chat_id = str(body.get("chat_id", "default"))
    action = body.get("action")
    log.info("chat=%s action=%s", chat_id, action)
    try:
        async with b.lock:
            if action == "close":
                await b.close(chat_id)
                return web.json_response({"ok": True})
            page = await b.page(chat_id)
            if action == "goto":
                url = await asyncio.to_thread(check_url, body["url"])
                await page.goto(url, timeout=TIMEOUT_MS, wait_until="domcontentloaded")
            elif action == "click":
                await page.get_by_text(body["text"], exact=False).first.click(timeout=TIMEOUT_MS)
                await page.wait_for_load_state("domcontentloaded", timeout=TIMEOUT_MS)
            elif action == "fill":
                field = page.get_by_label(body["field"]).or_(page.get_by_placeholder(body["field"])).first
                await field.fill(body["value"], timeout=TIMEOUT_MS)
                if body.get("submit"):
                    await field.press("Enter")
                    await page.wait_for_load_state("domcontentloaded", timeout=TIMEOUT_MS)
            elif action == "back":
                await page.go_back(timeout=TIMEOUT_MS)
            elif action == "screenshot":
                png = await page.screenshot(type="png")
                return web.json_response({"ok": True, "url": page.url,
                                          "png_base64": base64.b64encode(png).decode()})
            elif action != "read":
                return web.json_response({"ok": False, "error": f"action inconnue : {action}"}, status=400)
            await page.wait_for_timeout(500)
            return web.json_response({"ok": True, **await snapshot(page)})
    except (PWError, ValueError, KeyError) as exc:
        return web.json_response({"ok": False, "error": str(exc).splitlines()[0][:500]}, status=400)


async def health(_: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def on_startup(app: web.Application) -> None:
    app["browser"] = Browser()
    await app["browser"].start()
    app["reaper"] = asyncio.create_task(app["browser"].reaper())
    log.info("navigateur prêt (réseau local %s)", "autorisé" if ALLOW_PRIVATE else "bloqué")


def main() -> None:
    app = web.Application()
    app.router.add_post("/act", act)
    app.router.add_get("/health", health)
    app.on_startup.append(on_startup)
    web.run_app(app, host="0.0.0.0", port=8000)


if __name__ == "__main__":
    main()
