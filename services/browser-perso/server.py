"""Contrôleur du navigateur connecté de HomeGofer.

Un seul Chromium VISIBLE (écran :99, visible via noVNC) avec un profil persistant : l'utilisateur s'y connecte lui-même
à ses comptes pendant un « passage de main ». L'agent le pilote via POST /act, avec des garde-fous appliqués ICI,
pas seulement dans le prompt :
- sites autorisés (state/allow.json) : hors liste, la navigation est refusée ; en ajouter un passe par Confirmer ;
- jamais de saisie dans un champ mot de passe, carte bancaire, IBAN ou code de double authentification ;
- tout envoi (bouton submit, « réserver », « valider »…, ou fill avec submit) exige un jeton de confirmation ;
- ce qui ressemble à un paiement est refusé : la main passe à l'utilisateur ;
- jamais de chrome://, chrome-extension://, ni d'adresse du réseau local ; aucun cookie n'est jamais renvoyé ;
- pendant un passage de main, l'agent n'a plus la main (toutes ses actions sont refusées).
"""
import asyncio
import base64
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import time
from pathlib import Path
from urllib.parse import urlparse

from aiohttp import web
from playwright.async_api import Error as PWError, async_playwright

logging.basicConfig(level=logging.INFO, format="%(asctime)s browser-perso %(levelname)s %(message)s")
log = logging.getLogger("browser-perso")

PROFILE = os.environ.get("PROFILE_DIR", "/perso/profile")
STATE = Path(os.environ.get("STATE_DIR", "/perso/state"))
ALLOW_FILE = STATE / "allow.json"
MAX_TEXT = 12000
TIMEOUT_MS = 20000
CONFIRM_TTL = 900
DEFAULT_ALLOW = ["thefork.fr", "lafourchette.com"]

SENSITIVE = re.compile(r"pass|mot.?de.?passe|mdp|card|carte|cvv|cvc|cryptogram|iban|bic|swift|expir|"
                       r"otp|one.?time|2fa|totp|code.?(de.?)?(v[ée]rification|s[ée]curit[ée]|sms|confirmation)|"
                       r"verification.?code|security.?code|pin\b", re.I)
SUBMIT_WORDS = re.compile(r"r[ée]serv|valid|envoy|confirm|command|abonn|d[ée]sabonn|supprim|annuler la r[ée]servation|"
                          r"connexion|se connecter|identifi|log.?in|sign.?in|"
                          r"inscri|enregistr|publier|poster|book|submit|send|confirm|order|subscribe|unsubscribe|"
                          r"delete|remove|sign.?up|register|apply|postuler", re.I)
PAYMENT_WORDS = re.compile(r"pay|paie|paiement|payer|r[èe]gl(er|ement)|checkout|acheter|achat|buy|purchase|"
                           r"carte bancaire|credit card|place order|passer (la )?commande|finaliser", re.I)


# ---------- sites autorisés et adresses ----------

def load_allow() -> list[str]:
    try:
        return sorted(set(json.loads(ALLOW_FILE.read_text())))
    except (OSError, ValueError):
        return list(DEFAULT_ALLOW)


def save_allow(domains: list[str]) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    ALLOW_FILE.write_text(json.dumps(sorted(set(domains)), indent=1))


def domain_allowed(host: str, allow: list[str]) -> bool:
    host = (host or "").lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in allow)


_ip_cache: dict[str, bool] = {}


def is_private(host: str) -> bool:
    if host in _ip_cache:
        return _ip_cache[host]
    try:
        bad = any(ipaddress.ip_address(i[4][0]).is_private or ipaddress.ip_address(i[4][0]).is_loopback
                  or ipaddress.ip_address(i[4][0]).is_link_local or ipaddress.ip_address(i[4][0]).is_reserved
                  for i in socket.getaddrinfo(host, None))
    except OSError:
        bad = False  # nom introuvable : la requête échouera d'elle-même
    _ip_cache[host] = bad
    return bad


def normalize(url: str) -> str:
    if not urlparse(url).scheme:
        url = "https://" + url
    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        raise ValueError("seuls http et https sont autorisés")
    return url


# ---------- navigateur ----------

def keep_sessions() -> None:
    """Réglage « Continuer là où je m'étais arrêté » : Chromium garde alors aussi les cookies de session,
    sinon beaucoup de sites déconnecteraient l'utilisateur à chaque redémarrage du conteneur."""
    prefs_file = Path(PROFILE) / "Default" / "Preferences"
    prefs_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        prefs = json.loads(prefs_file.read_text())
    except (OSError, ValueError):
        prefs = {}
    prefs.setdefault("session", {})["restore_on_startup"] = 1
    prefs.setdefault("profile", {})["exit_type"] = "Normal"  # pas de bandeau « restaurer » après un arrêt brutal
    prefs_file.write_text(json.dumps(prefs))


class Perso:
    def __init__(self) -> None:
        self.ctx = None
        self.page = None
        self.lock = asyncio.Lock()
        self.handoff: dict | None = None      # {"reason", "since"} pendant que l'utilisateur a la main
        self.tokens: dict[str, dict] = {}     # jeton de confirmation -> {"sig", "exp"}
        # Les règles de sites ne s'appliquent qu'aux navigations déclenchées par l'AGENT : pendant une de ses
        # actions et quelques secondes après (redirections JavaScript). Quand l'utilisateur navigue lui-même dans
        # noVNC, rien n'est bloqué hormis le réseau local.
        self.agent_until = 0.0

    async def start(self) -> None:
        keep_sessions()
        pw = await async_playwright().start()
        # Fenêtre visible (écran virtuel) ; extensions permises pour que l'utilisateur puisse installer la sienne.
        self.ctx = await pw.chromium.launch_persistent_context(
            PROFILE, headless=False, no_viewport=True, locale="fr-FR", timezone_id="Europe/Paris",
            # Téléchargements acceptés : l'installation d'une extension depuis le Web Store passe par là. Ils restent
            # dans un dossier temporaire du conteneur ; aucune action de l'agent ne permet de les lire.
            accept_downloads=True, downloads_path="/tmp/downloads",
            # Flags par défaut de Playwright retirés pour que l'utilisateur puisse installer lui-même une extension
            # (gestionnaire de mots de passe) depuis le Chrome Web Store : sans eux, l'installation tourne à l'infini.
            ignore_default_args=["--disable-extensions", "--disable-background-networking",
                                 "--disable-component-update"],
            # Pas de GPU dans le conteneur : rendu logiciel allégé (pas d'animations ni de défilement doux).
            args=["--disable-dev-shm-usage", "--window-position=0,0", "--window-size=1280,800",
                  "--disable-gpu", "--disable-smooth-scrolling", "--wm-window-animations-disabled",
                  "--force-device-scale-factor=1",
                  "--no-first-run", "--password-store=basic"])
        await self.ctx.route("**/*", self.guard)
        self.ctx.on("page", self._on_page)
        # Chromium rouvre tous les onglets de la session précédente (réglage nécessaire pour garder les cookies) :
        # on n'en garde qu'un, vide, pour ne pas charger des pages inutiles en mémoire au démarrage.
        pages = list(self.ctx.pages)
        self.page = pages[0] if pages else await self.ctx.new_page()
        for extra in pages[1:]:
            await extra.close()
        try:
            await self.page.goto("about:blank")
        except PWError:
            pass

    def _on_page(self, page) -> None:
        self.page = page  # un nouvel onglet (lien target=_blank) devient la page active

    async def guard(self, route) -> None:
        req = route.request
        url = urlparse(req.url)
        if url.scheme in ("data", "blob"):
            return await route.continue_()
        if url.scheme not in ("http", "https") or await asyncio.to_thread(is_private, url.hostname or ""):
            return await route.abort()
        # Navigation de la page principale déclenchée par l'agent : seulement vers un site autorisé.
        try:
            main_nav = req.is_navigation_request() and req.frame == req.frame.page.main_frame
        except PWError:
            main_nav = False  # requête sans page (service worker…) : soumise seulement au filtre d'adresses
        agent_driving = not self.handoff and time.time() < self.agent_until
        if agent_driving and main_nav and not domain_allowed(url.hostname, load_allow()):
            log.info("navigation refusée vers %s", url.hostname)
            return await route.abort("blockedbyclient")
        await route.continue_()

    def current(self):
        live = [p for p in self.ctx.pages if not p.is_closed()]
        if self.page not in live:
            self.page = live[-1] if live else None
        return self.page

    def make_token(self, sig: dict) -> str:
        now = time.time()
        self.tokens = {k: v for k, v in self.tokens.items() if v["exp"] > now}
        token = secrets.token_urlsafe(16)
        self.tokens[token] = {"sig": json.dumps(sig, sort_keys=True), "exp": now + CONFIRM_TTL}
        return token

    def use_token(self, token: str | None, sig: dict) -> bool:
        t = self.tokens.pop(token or "", None)
        return bool(t and t["exp"] > time.time() and t["sig"] == json.dumps(sig, sort_keys=True))


async def locate(page, action: str, target: str):
    """Ordre de priorité explicite (et non l'ordre du DOM) : bouton, puis lien, puis texte ; libellé, puis placeholder."""
    if action == "click":
        candidates = (page.get_by_role("button", name=target), page.get_by_role("link", name=target),
                      page.get_by_role("button", name=re.compile(re.escape(target), re.I)),
                      page.get_by_text(target, exact=True), page.get_by_text(target, exact=False))
    else:
        candidates = (page.get_by_label(target), page.get_by_placeholder(target),
                      page.get_by_label(re.compile(re.escape(target), re.I)))
    for _ in range(2):  # laisse une chance à la page de finir de se charger
        for loc in candidates:
            if await loc.count():
                return loc.first
        await page.wait_for_timeout(1500)
    return None


async def describe_element(el) -> dict:
    return await el.evaluate("""el => {
        // l'élément réellement cliquable (un <i> ou <span> dans un bouton compte comme le bouton)
        const e = el.closest('button, input, a, select, textarea, [role=button], [role=link]') || el;
        const labels = e.labels ? Array.from(e.labels).map(l => l.innerText).join(' ') : '';
        const form = e.form || e.closest('form');
        return {tag: e.tagName.toLowerCase(), type: (e.getAttribute('type') || '').toLowerCase(),
                autocomplete: (e.getAttribute('autocomplete') || '').toLowerCase(),
                name: e.getAttribute('name') || '', id: e.id || '', placeholder: e.getAttribute('placeholder') || '',
                aria: e.getAttribute('aria-label') || '', labels: labels,
                text: (e.innerText || e.value || '').trim().slice(0, 120),
                in_form: !!form, form_action: form ? (form.getAttribute('action') || '') : ''};
    }""")


def sensitive_field(d: dict) -> str | None:
    if d["type"] == "password":
        return "champ mot de passe"
    if d["autocomplete"].startswith("cc-") or d["autocomplete"] in ("one-time-code", "current-password", "new-password"):
        return f"champ protégé ({d['autocomplete']})"
    blob = " ".join(d[k] for k in ("name", "id", "placeholder", "aria", "labels"))
    if SENSITIVE.search(blob):
        return "champ sensible (mot de passe, carte, IBAN ou code de vérification)"
    return None


def is_submit(d: dict) -> bool:
    if d["tag"] in ("button", "input") and d["type"] == "submit":
        return True
    if d["tag"] == "button" and d["type"] == "" and d["in_form"]:
        return True  # un <button> sans type dans un formulaire envoie le formulaire
    return bool(SUBMIT_WORDS.search(d["text"] + " " + d["aria"]))


async def snapshot(page) -> dict:
    text = await page.evaluate("() => document.body ? document.body.innerText : ''")
    links = await page.evaluate("""() => Array.from(document.querySelectorAll('a[href]')).slice(0, 40)
        .map(a => ({text: (a.innerText || '').trim().slice(0, 80), href: a.href}))
        .filter(l => l.text && l.href.startsWith('http'))""")
    return {"url": page.url, "title": await page.title(), "text": text[:MAX_TEXT],
            "truncated": len(text) > MAX_TEXT, "links": links}


async def shot(page) -> str:
    return base64.b64encode(await page.screenshot(type="png")).decode()


def blocked(msg: str, **extra) -> web.Response:
    return web.json_response({"ok": False, "error": msg, **extra})


# ---------- actions ----------

async def act(request: web.Request) -> web.Response:
    b: Perso = request.app["perso"]
    body = await request.json()
    action = body.get("action", "")
    log.info("action %s", action)  # jamais d'URL complète, de valeur saisie ni de cookie dans les logs
    try:
        async with b.lock:
            if action == "status":
                return web.json_response({"ok": True, "handoff": b.handoff, "sites": load_allow()})
            if action == "allow_list":
                return web.json_response({"ok": True, "sites": load_allow()})
            if action == "allow_add":  # n'arrive qu'après le bouton Confirmer côté bot
                d = body["domain"].lower().strip().removeprefix("www.")
                if not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", d):
                    return blocked("domaine invalide")
                save_allow(load_allow() + [d])
                return web.json_response({"ok": True, "sites": load_allow()})
            if action == "handoff_start":
                url = body.get("url")
                if url:  # demandé par l'utilisateur (/connexion) : ouvrir la page de connexion avant de lui passer la main
                    url = normalize(url)
                    host = urlparse(url).hostname or ""
                    if await asyncio.to_thread(is_private, host):
                        return blocked("adresse locale refusée")
                    b.handoff = {"reason": body.get("reason", "")[:300], "since": time.time()}
                    page = b.current() or await b.ctx.new_page()
                    try:
                        await page.goto(url, timeout=TIMEOUT_MS, wait_until="domcontentloaded")
                    except PWError:
                        pass
                b.handoff = {"reason": body.get("reason", "")[:300], "since": time.time()}
                return web.json_response({"ok": True})
            if action == "handoff_end":
                b.handoff = None
                page = b.current()
                return web.json_response({"ok": True, **(await snapshot(page) if page else {})})
            if b.handoff:
                return blocked("L'utilisateur a la main sur le navigateur : attends qu'il ait cliqué « J'ai fini ».",
                               handoff_active=True)

            page = b.current() or await b.ctx.new_page()
            # Si l'utilisateur a laissé la page sur un site hors liste, l'agent ne peut que repartir d'un site autorisé.
            here = urlparse(page.url)
            if (action not in ("goto", "screenshot") and here.scheme in ("http", "https")
                    and not domain_allowed(here.hostname, load_allow())):
                return blocked(f"la page actuelle ({here.hostname}) n'est pas dans les sites autorisés : "
                               "ouvre d'abord un site autorisé avec goto.", needs_allow=(here.hostname or "").removeprefix("www."))
            if here.scheme not in ("http", "https", "about") and action not in ("goto",):
                return blocked("page interne du navigateur : ouvre d'abord un site autorisé avec goto.")
            b.agent_until = float("inf")  # l'agent pilote : règles de sites actives
            if action == "goto":
                url = normalize(body["url"])
                host = urlparse(url).hostname or ""
                if not domain_allowed(host, load_allow()):
                    return blocked(f"site non autorisé : {host}", needs_allow=host.removeprefix("www."))
                await page.goto(url, timeout=TIMEOUT_MS, wait_until="domcontentloaded")
            elif action == "read":
                pass
            elif action == "back":
                await page.go_back(timeout=TIMEOUT_MS)
            elif action == "screenshot":
                return web.json_response({"ok": True, "url": page.url, "png_base64": await shot(page)})
            elif action in ("click", "fill"):
                target = body["text"] if action == "click" else body["field"]
                el = await locate(page, action, target)
                if el is None:
                    return blocked(f"élément introuvable : « {target} »")
                d = await describe_element(el)
                if action == "fill" and (why := sensitive_field(d)):
                    return blocked(f"{why} : c'est à l'utilisateur de le remplir.", handoff_required=why)
                submitting = is_submit(d) if action == "click" else bool(body.get("submit"))
                if submitting:
                    probe = " ".join([d["text"], d["aria"], page.url, await page.title()])
                    if PAYMENT_WORDS.search(probe):
                        return blocked("cela ressemble à un paiement : je ne le fais jamais, c'est à l'utilisateur.",
                                       handoff_required="paiement")
                    sig = {"action": action, "target": target, "value": body.get("value"), "url": page.url}
                    if not b.use_token(body.get("confirm_token"), sig):
                        what = f"cliquer sur « {d['text'] or target} »" if action == "click" \
                            else f"remplir « {target} » avec « {body.get('value', '')} » puis valider"
                        return web.json_response({
                            "ok": False, "needs_confirm": True, "token": b.make_token(sig),
                            "summary": f"Sur {urlparse(page.url).hostname} : {what}",
                            "png_base64": await shot(page)})
                if action == "click":
                    await el.click(timeout=TIMEOUT_MS)
                else:
                    await el.fill(body.get("value", ""), timeout=TIMEOUT_MS)
                    if body.get("submit"):
                        await el.press("Enter")
                try:
                    await page.wait_for_load_state("domcontentloaded", timeout=TIMEOUT_MS)
                except PWError:
                    pass
                page = b.current()
            else:
                return blocked(f"action inconnue : {action}")
            await page.wait_for_timeout(600)
            return web.json_response({"ok": True, **await snapshot(page)})
    except (PWError, ValueError, KeyError) as exc:
        return blocked(str(exc).splitlines()[0][:400])
    finally:
        if b.agent_until == float("inf"):
            b.agent_until = time.time() + 5  # couvre les redirections différées après l'action


async def on_cleanup(app: web.Application) -> None:
    # Fermeture propre (docker stop) : Chromium écrit ses cookies et son profil sur le disque.
    try:
        await app["perso"].ctx.close()
    except Exception as exc:
        log.warning("fermeture du navigateur : %s", exc)


async def health(_: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def on_startup(app: web.Application) -> None:
    if not ALLOW_FILE.exists():
        save_allow(DEFAULT_ALLOW)
    app["perso"] = Perso()
    await app["perso"].start()
    log.info("navigateur connecté prêt (%d site(s) autorisé(s))", len(load_allow()))


def main() -> None:
    app = web.Application()
    app.router.add_post("/act", act)
    app.router.add_get("/health", health)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    web.run_app(app, host="0.0.0.0", port=8000, access_log=None)


if __name__ == "__main__":
    main()
