"""homegofer-homeassistant : seul conteneur qui détient le jeton Home Assistant de l'utilisateur.

Le bot appelle POST /act. Garde-fous appliqués ICI :
- liste blanche (state/allow.json) : une entité absente est invisible et intouchable ;
- chaque entité a une règle : « read » (lecture seule), « direct » (action sans confirmation) ou « confirm » ;
- services permis par domaine, avec des bornes (chauffage 16 à 23 °C, luminosité 0 à 100 %…) ;
- sécurité (déverrouiller, désarmer, ouvrir un garage ou un portail) : toujours Confirmer, et jamais depuis une
  tâche planifiée, quelle que soit la règle de l'entité ;
- une action « confirm » exige un jeton de confirmation à usage unique, créé ici, que le bot ne remet qu'après
  le clic de l'utilisateur.
Le jeton Home Assistant n'est jamais renvoyé ni journalisé.
"""
import fnmatch
import json
import logging
import os
import secrets
import time
from pathlib import Path

import aiohttp
from aiohttp import web

logging.basicConfig(level=logging.INFO, format="%(asctime)s homeassistant %(levelname)s %(message)s")
log = logging.getLogger("homeassistant")

HA_URL = os.environ.get("HA_URL", "http://homeassistant.local:8123").rstrip("/")
TOKEN_FILE = os.environ.get("HA_TOKEN_FILE", "/run/secrets/homeassistant_token")
ALLOW_FILE = Path(os.environ.get("HA_ALLOW_FILE", "/state/allow.json"))
CONFIRM_TTL = 900

# Services permis par domaine, et contrôle des données envoyées.
SERVICES = {
    "light": {"turn_on", "turn_off", "toggle"},
    "cover": {"open_cover", "close_cover", "stop_cover", "set_cover_position"},
    "climate": {"set_temperature", "set_hvac_mode", "turn_on", "turn_off"},
    "fan": {"turn_on", "turn_off", "set_percentage"},
    "media_player": {"media_play", "media_pause", "media_stop", "volume_set", "volume_mute", "turn_on", "turn_off"},
    "switch": {"turn_on", "turn_off"},
    "script": {"turn_on"},
    "scene": {"turn_on"},
    "lock": {"lock", "unlock"},
    "alarm_control_panel": {"alarm_arm_home", "alarm_arm_away", "alarm_arm_night", "alarm_disarm"},
}
DATA_RULES = {  # champ -> (min, max) ; tout autre champ est refusé
    "brightness_pct": (0, 100), "color_temp_kelvin": (2000, 6500), "position": (0, 100),
    "temperature": (16, 23), "percentage": (0, 100), "volume_level": (0, 1), "is_volume_muted": None,
    "hvac_mode": {"heat", "off", "auto"},
}
READ_ATTRS = ("friendly_name", "device_class", "unit_of_measurement", "brightness", "current_position",
              "current_temperature", "temperature", "hvac_action", "volume_level", "media_title", "percentage")


def load_allow() -> dict:
    try:
        return json.loads(ALLOW_FILE.read_text())
    except (OSError, ValueError):
        return {"rules": {}}


def rule_for(entity_id: str, allow: dict) -> str | None:
    rules = allow.get("rules", {})
    if entity_id in rules:
        return rules[entity_id]
    for pattern, rule in rules.items():  # motifs du type « sensor.* »
        if "*" in pattern and fnmatch.fnmatch(entity_id, pattern):
            return rule
    return None


def is_security(domain: str, service: str, attrs: dict) -> bool:
    if domain == "lock" and service == "unlock":
        return True
    if domain == "alarm_control_panel" and service == "alarm_disarm":
        return True
    return domain == "cover" and attrs.get("device_class") in ("garage", "gate", "door") \
        and service in ("open_cover", "set_cover_position")


class HA:
    def __init__(self) -> None:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            self.headers = {"Authorization": f"Bearer {f.read().strip()}"}
        self.http: aiohttp.ClientSession | None = None
        self.tokens: dict[str, dict] = {}

    async def req(self, method: str, path: str, **kw):
        if self.http is None:
            self.http = aiohttp.ClientSession(headers=self.headers, timeout=aiohttp.ClientTimeout(total=15))
        async with self.http.request(method, f"{HA_URL}{path}", **kw) as r:
            if r.status >= 400:
                raise RuntimeError(f"Home Assistant a répondu {r.status}")
            return await r.json(content_type=None)

    def make_token(self, sig: str) -> str:
        now = time.time()
        self.tokens = {k: v for k, v in self.tokens.items() if v["exp"] > now}
        t = secrets.token_urlsafe(16)
        self.tokens[t] = {"sig": sig, "exp": now + CONFIRM_TTL}
        return t

    def use_token(self, token: str | None, sig: str) -> bool:
        t = self.tokens.pop(token or "", None)
        return bool(t and t["exp"] > time.time() and t["sig"] == sig)


def compact(s: dict, rule: str) -> dict:
    a = s.get("attributes", {})
    return {"entity_id": s["entity_id"], "état": s["state"], "règle": rule,
            **{k: a[k] for k in READ_ATTRS if k in a and a[k] is not None}}


def check_data(domain: str, data: dict) -> dict:
    clean = {}
    for k, v in (data or {}).items():
        if k not in DATA_RULES:
            raise ValueError(f"paramètre non permis : {k}")
        rule = DATA_RULES[k]
        if isinstance(rule, tuple):
            if not isinstance(v, (int, float)) or not rule[0] <= v <= rule[1]:
                raise ValueError(f"{k} doit être entre {rule[0]} et {rule[1]}")
        elif isinstance(rule, set) and v not in rule:
            raise ValueError(f"{k} doit valoir l'un de {sorted(rule)}")
        clean[k] = v
    return clean


async def act(request: web.Request) -> web.Response:
    ha: HA = request.app["ha"]
    body = await request.json()
    action = body.get("action")
    allow = load_allow()
    try:
        if action == "list":
            states = await ha.req("GET", "/api/states")
            domain = body.get("domain")
            out = [compact(s, r) for s in states
                   if (r := rule_for(s["entity_id"], allow)) and (not domain or s["entity_id"].startswith(domain + "."))
                   and s["state"] != "unavailable"]
            if not domain:  # vue d'ensemble : les appareils pilotables d'abord, les capteurs seulement comptés
                passive = ("sensor.", "binary_sensor.", "weather.")
                devices = [e for e in out if not e["entity_id"].startswith(passive)]
                counts = {}
                for e in out:
                    if e["entity_id"].startswith(passive):
                        d = e["entity_id"].split(".")[0]
                        counts[d] = counts.get(d, 0) + 1
                return web.json_response({"ok": True, "appareils": devices, "capteurs_disponibles": counts,
                                          "note": "pour les capteurs, refais list avec domain=sensor (ou binary_sensor, weather)"})
            return web.json_response({"ok": True, "entités": out[:80], "total": len(out)})
        if action == "state":
            eid = body["entity_id"]
            if not (rule := rule_for(eid, allow)):
                return web.json_response({"ok": False, "error": f"{eid} n'est pas dans la liste blanche"})
            return web.json_response({"ok": True, **compact(await ha.req("GET", f"/api/states/{eid}"), rule)})
        if action == "call":
            eid, service = body["entity_id"], body["service"]
            domain = eid.split(".")[0]
            rule = rule_for(eid, allow)
            if rule not in ("direct", "confirm"):
                return web.json_response({"ok": False, "error": f"{eid} : aucune action permise (lecture seule ou absent)"})
            if service not in SERVICES.get(domain, set()):
                return web.json_response({"ok": False, "error": f"service {domain}.{service} non permis"})
            data = check_data(domain, body.get("data") or {})
            st = await ha.req("GET", f"/api/states/{eid}")
            security = is_security(domain, service, st.get("attributes", {}))
            if body.get("task_mode") and (security or rule == "confirm"):
                return web.json_response({"ok": False, "error": "action impossible depuis une tâche planifiée"})
            if security or rule == "confirm":
                sig = json.dumps([eid, service, data], sort_keys=True)
                if not ha.use_token(body.get("confirm_token"), sig):
                    name = st.get("attributes", {}).get("friendly_name", eid)
                    detail = f" {data}" if data else ""
                    return web.json_response({"ok": False, "needs_confirm": True, "token": ha.make_token(sig),
                                              "summary": f"{name} : {service}{detail}"
                                                         + (" ⚠️ action de sécurité" if security else "")})
            await ha.req("POST", f"/api/services/{domain}/{service}", json={"entity_id": eid, **data})
            log.info("service %s.%s exécuté", domain, service)  # pas de données personnelles dans les logs
            after = await ha.req("GET", f"/api/states/{eid}")
            return web.json_response({"ok": True, **compact(after, rule)})
        return web.json_response({"ok": False, "error": f"action inconnue : {action}"})
    except (ValueError, KeyError) as exc:
        return web.json_response({"ok": False, "error": str(exc)})
    except (RuntimeError, aiohttp.ClientError, TimeoutError) as exc:
        return web.json_response({"ok": False, "error": f"Home Assistant injoignable ou en erreur : {exc}"})


async def health(_: web.Request) -> web.Response:
    return web.json_response({"ok": True})


async def on_startup(app: web.Application) -> None:
    if not ALLOW_FILE.exists():  # première fois : liste blanche proposée (à valider par l'utilisateur)
        ALLOW_FILE.write_text((Path(__file__).parent / "allow.example.json").read_text())
    app["ha"] = HA()
    cfg = await app["ha"].req("GET", "/api/config")
    log.info("Home Assistant %s joint ; %d règle(s) dans la liste blanche", cfg.get("version"),
             len(load_allow().get("rules", {})))


def main() -> None:
    app = web.Application()
    app.router.add_post("/act", act)
    app.router.add_get("/health", health)
    app.on_startup.append(on_startup)
    web.run_app(app, host="0.0.0.0", port=8080, access_log=None)


if __name__ == "__main__":
    main()
