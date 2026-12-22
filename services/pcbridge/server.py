"""pcbridge : pont entre HomeGofer et le PC Windows, seul détenteur du jeton de l'agent Windows.

- Réveil Wake-on-LAN (paquet magique vers l'adresse MAC du PC).
- Commandes PowerShell : lecture seule -> directe ; tout le reste -> jeton de confirmation (bouton Confirmer
  dans Telegram, géré par le bot) ; jamais en tâche planifiée.
- Écran (capture, zoom, souris/clavier), lancement d'applications, veille/extinction (avec Confirmer).
- Journal complet de chaque appel dans /state/pc_log.jsonl (sortie tronquée), jamais le jeton.
Réseau de l'hôte (seul moyen d'envoyer un paquet magique en diffusion sur le LAN) :
- 6084 : API du bot, acceptée seulement depuis les réseaux Docker (hors LAN, voir LAN_NET) ET avec l'en-tête X-Bridge-Token
  (secret pcbridge_token partagé avec le bot) ;
- 6083 : POST /pair seulement (appairage de l'agent Windows avec un code à 6 chiffres, 10 min, usage unique).
Contrat de l'agent : windows/pc-agent/API.md.
"""
import asyncio
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import time
from pathlib import Path

import aiohttp
from aiohttp import web

logging.basicConfig(level=logging.INFO, format="%(asctime)s pcbridge %(levelname)s %(message)s")
log = logging.getLogger("pcbridge")

STATE = Path(os.environ.get("STATE_DIR", "/state"))
TOKEN_FILE = STATE / "agent_token"
PC_FILE = STATE / "pc.json"
LOG_FILE = STATE / "pc_log.jsonl"
DEFAULT_PC = {"ip": os.environ.get("PC_IP", ""), "mac": os.environ.get("PC_MACS", ""), "port": 8765}
BRIDGE_TOKEN = Path(os.environ.get("BRIDGE_TOKEN_FILE", "/run/secrets/pcbridge_token")).read_text().strip()
if not BRIDGE_TOKEN:  # un jeton vide laisserait passer toute requête venue d'un réseau Docker
    raise SystemExit("secret pcbridge_token vide")
# Réseaux Docker du bot (172.16/12 et 192.168.x) ; le LAN lui-même est refusé.
DOCKER_NETS = [ipaddress.ip_network(n) for n in ("172.16.0.0/12", "192.168.0.0/16")]
LAN_NET = ipaddress.ip_network(os.environ.get("LAN_NET", "192.168.1.0/24"))
API_PORT = int(os.environ.get("API_PORT", "6084"))
PAIR_PORT = int(os.environ.get("PAIR_PORT", "6083"))
CONFIRM_TTL = 900

READ_FIRST = re.compile(
    r"^(get-[a-z]+|nvidia-smi(\.exe)?|winget(\.exe)?\s+(list|show|search)|dir|ls|gci|type|cat|where(\.exe)?|"
    r"whoami|hostname|ipconfig|systeminfo|tasklist|test-connection|test-netconnection|resolve-dnsname|ping|"
    r"select-object|select|where-object|\?|sort-object|sort|format-table|ft|format-list|fl|measure-object|"
    r"out-string|echo|write-output|group-object)\b", re.I)
FORBIDDEN = re.compile(
    r"[;&<>`]|\$\(|@\(|\b(remove|set|new|stop|start|invoke|restart|install|uninstall|add|clear|disable|enable|"
    r"rename|move|copy|out-file|export|import|register|unregister|format-volume|mount|dismount|suspend|resume|"
    r"update|upgrade|del|rm|erase|rd|rmdir|md|mkdir|reg|sc|net|shutdown|taskkill|iex|icm|iwr|irm|curl|wget|"
    r"powershell|pwsh|cmd|wmic|bcdedit|diskpart|schtasks)\b|-encodedcommand|-enc\b", re.I)

pair_codes: dict[str, float] = {}
confirm_tokens: dict[str, dict] = {}


def is_read_only(command: str) -> bool:
    c = command.strip()
    if not c or FORBIDDEN.search(c):
        return False
    return all(READ_FIRST.match(seg.strip()) for seg in c.split("|"))


def pc() -> dict:
    try:
        return {**DEFAULT_PC, **json.loads(PC_FILE.read_text())}
    except (OSError, ValueError):
        return dict(DEFAULT_PC)


def token() -> str | None:
    try:
        return TOKEN_FILE.read_text().strip() or None
    except OSError:
        return None


def journal(entry: dict) -> None:
    entry = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), **entry}
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False)[:4000] + "\n")


def make_confirm(sig: str) -> str:
    now = time.time()
    for k in [k for k, v in confirm_tokens.items() if v["exp"] < now]:
        confirm_tokens.pop(k, None)
    t = secrets.token_urlsafe(16)
    confirm_tokens[t] = {"sig": sig, "exp": now + CONFIRM_TTL}
    return t


def use_confirm(t: str | None, sig: str) -> bool:
    c = confirm_tokens.pop(t or "", None)
    return bool(c and c["exp"] > time.time() and c["sig"] == sig)


async def agent(request_app, method: str, path: str, payload: dict | None = None, timeout: float = 30):
    tok = token()
    if not tok:
        return 503, {"error": "PC pas encore appairé : lance l'installation sur le PC et /pc appairer"}
    p = pc()
    try:
        async with request_app["http"].request(method, f"http://{p['ip']}:{p['port']}{path}", json=payload,
                                               headers={"Authorization": f"Bearer {tok}"},
                                               timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            return r.status, await r.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
        return 504, {"error": "PC injoignable (éteint ou en veille ?) : /pc on pour le réveiller"}


def reply(status: int, data: dict) -> web.Response:
    return web.json_response(data, status=200 if status < 300 else status)


# ---------- réveil ----------

def magic_packet(macs: str) -> int:
    """Paquet magique vers chaque adresse MAC connue du PC."""
    sent = 0
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for mac in macs.split(","):
            raw = bytes.fromhex(re.sub(r"[^0-9a-fA-F]", "", mac))
            if len(raw) != 6:
                continue
            pkt = b"\xff" * 6 + raw * 16
            for addr in (str(LAN_NET.broadcast_address), "255.255.255.255"):
                for port in (9, 7):
                    s.sendto(pkt, (addr, port))
            sent += 1
    if not sent:
        raise ValueError("aucune adresse MAC valide")
    return sent


async def wake(request: web.Request) -> web.Response:
    macs = ",".join(x for x in {*DEFAULT_PC["mac"].split(","), *pc().get("mac", "").split(",")} if x)
    if not macs:
        return reply(400, {"error": "adresse MAC du PC inconnue"})
    st, data = await agent(request.app, "GET", "/status", timeout=3)
    if st == 200 or (not token() and await _port_open(pc()["ip"], 8090)):
        return reply(200, {"ok": True, "deja_eveille": True, **(data if st == 200 else {})})
    magic_packet(macs)
    journal({"op": "wake"})
    if request.query.get("nowait"):
        request.app["bg"] = asyncio.get_running_loop().create_task(_wait_awake(request.app))
        return reply(200, {"ok": True, "envoye": True})
    data = await _wait_awake(request.app)
    if data:
        return reply(200, {"ok": True, "reveille": True, **data})
    return reply(504, {"error": "le PC ne répond pas après le réveil (WoL désactivé dans le BIOS, câble réseau, ou agent arrêté ?)"})


async def _port_open(ip: str, port: int) -> bool:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(ip, port), 2)
        w.close()
        return True
    except (OSError, asyncio.TimeoutError):
        return False


async def _wait_awake(app) -> dict | None:
    for _ in range(30):  # jusqu'à ~90 s pour sortir de veille et relancer l'agent
        await asyncio.sleep(3)
        if not token():  # pas encore appairé : on vérifie seulement que Whisper (port 8090) répond
            if await _port_open(pc()["ip"], 8090):
                return {"hostname": "PC (agent pas encore installé)"}
            continue
        st, data = await agent(app, "GET", "/status", timeout=3)
        if st == 200:
            await agent(app, "POST", "/mark_wake", {})
            return data
    return None


# ---------- commandes et actions ----------

async def status(request: web.Request) -> web.Response:
    st, data = await agent(request.app, "GET", "/status", timeout=5)
    if st == 503 and await _port_open(pc()["ip"], 8090):
        return reply(200, {"joignable": True, "hostname": "PC", "whisper_running": True,
                           "detail": "agent HomeGofer pas encore installé/appairé"})
    return reply(200, {"joignable": st == 200, **(data if st == 200 else {"detail": data.get("error")})})


async def run(request: web.Request) -> web.Response:
    body = await request.json()
    command = str(body.get("command", "")).strip()
    if not command:
        return reply(400, {"error": "commande vide"})
    if body.get("task_mode"):
        return reply(403, {"error": "aucune commande sur le PC depuis une tâche planifiée ou une mission"})
    ro = is_read_only(command)
    if not ro and not use_confirm(body.get("confirm_token"), "run:" + command):
        return reply(200, {"needs_confirm": True, "token": make_confirm("run:" + command), "command": command})
    st, data = await agent(request.app, "POST", "/run", {"command": command, "timeout_s": min(int(body.get("timeout_s", 60)), 120)},
                           timeout=130)
    journal({"op": "run", "lecture_seule": ro, "command": command, "status": st, "exit_code": data.get("exit_code"),
             "stdout": (data.get("stdout") or "")[:1500], "stderr": (data.get("stderr") or "")[:500]})
    return reply(st, {"lecture_seule": ro, **data})


async def passthrough(request: web.Request) -> web.Response:
    path = "/" + request.match_info["what"]
    body = await request.json() if request.can_read_body else {}
    if body.pop("task_mode", False):
        return reply(403, {"error": "aucune action sur le PC depuis une tâche planifiée ou une mission"})
    if path == "/launch" and not re.fullmatch(r"https?://[^\s\"']+|[A-Za-z0-9 ._-]{1,60}", str(body.get("target", ""))):
        sig = "launch:" + str(body.get("target"))
        if not use_confirm(body.pop("confirm_token", None), sig):
            return reply(200, {"needs_confirm": True, "token": make_confirm(sig), "target": body.get("target")})
    body.pop("confirm_token", None) if path == "/launch" else None
    if path == "/power" and body.get("action") in ("sleep", "shutdown"):
        sig = "power:" + body["action"]
        if not use_confirm(body.pop("confirm_token", None), sig):
            return reply(200, {"needs_confirm": True, "token": make_confirm(sig), "action": body["action"]})
    st, data = await agent(request.app, "POST", path, body, timeout=40)
    if path != "/screenshot" and path != "/zoom":
        journal({"op": path.strip("/"), "input": {k: v for k, v in body.items() if k != "text" or path != "/input"}
                 | ({"text_len": len(body.get("text", ""))} if path == "/input" and body.get("text") else {}),
                 "status": st})
    return reply(st, data)


async def pair_code(_: web.Request) -> web.Response:
    code = f"{secrets.randbelow(10**6):06d}"
    pair_codes.clear()
    pair_codes[code] = time.time() + 600
    return web.json_response({"code": code, "ttl_s": 600})


# ---------- port public (LAN) : appairage ----------

async def pair(request: web.Request) -> web.Response:
    body = await request.json()
    code = str(body.get("code", ""))
    exp = pair_codes.pop(code, 0)
    if exp < time.time():
        log.warning("appairage refusé (code faux ou expiré)")
        return web.json_response({"error": "code faux ou expiré"}, status=403)
    if request.remote != pc()["ip"] and request.remote != DEFAULT_PC["ip"]:
        log.info("appairage depuis %s (adresse du PC mise à jour)", request.remote)
    tok = secrets.token_urlsafe(32)
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok)
    ip = request.remote if request.remote and ipaddress.ip_address(request.remote) in LAN_NET else pc()["ip"]
    info = {"ip": ip, "mac": re.sub(r"[^0-9a-fA-F:,-]", "", str(body.get("mac") or ""))[:80],
            "port": int(body.get("port") or 8765), "hostname": str(body.get("hostname", ""))[:60]}
    PC_FILE.write_text(json.dumps(info))
    journal({"op": "pair", "hostname": info["hostname"], "ip": info["ip"]})
    log.info("PC appairé (%s)", info["hostname"])
    return web.json_response({"token": tok})


@web.middleware
async def guard(request: web.Request, handler):
    try:
        src = ipaddress.ip_address(request.remote or "0.0.0.0")
    except ValueError:
        src = ipaddress.ip_address("0.0.0.0")
    if not any(src in n for n in DOCKER_NETS) or src in LAN_NET or not hmac.compare_digest(request.headers.get("X-Bridge-Token", ""), BRIDGE_TOKEN):
        return web.json_response({"error": "interdit"}, status=403)
    return await handler(request)


async def on_startup(app: web.Application) -> None:
    app["http"] = aiohttp.ClientSession()


async def on_cleanup(app: web.Application) -> None:
    await app["http"].close()


async def main() -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    internal = web.Application(client_max_size=10 * 1024 * 1024, middlewares=[guard])
    internal.add_routes([web.post("/wake", wake), web.get("/status", status), web.post("/run", run),
                         web.post("/pair_code", pair_code),
                         web.post(r"/{what:(screenshot|zoom|input|launch|power)}", passthrough)])
    public = web.Application(client_max_size=64 * 1024)
    public.add_routes([web.post("/pair", pair)])
    for a in (internal, public):
        a.on_startup.append(on_startup)
        a.on_cleanup.append(on_cleanup)
    r1, r2 = web.AppRunner(internal, access_log=None), web.AppRunner(public, access_log=None)
    await r1.setup()
    await r2.setup()
    await web.TCPSite(r1, "0.0.0.0", API_PORT).start()
    await web.TCPSite(r2, "0.0.0.0", PAIR_PORT).start()
    log.info("pcbridge prêt (PC %s, appairé : %s)", pc()["ip"], "oui" if token() else "non")
    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())
