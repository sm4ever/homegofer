"""Position de l'utilisateur (partagée dans Telegram) et services de carte OpenStreetMap, sans clé.

- Seule la DERNIÈRE position est gardée (/data/location.json, droits 600), effacée après 24 h.
  Jamais en mémoire long terme, jamais dans les logs.
- Adresse : Nominatim (1 requête par seconde au plus). Lieux proches : Overpass. Itinéraires : OSRM
  (serveurs routing.openstreetmap.de, à pied / vélo / voiture). User-Agent générique, sans nom ni e-mail.
"""
import asyncio
import json
import math
import os
import time
from pathlib import Path

import aiohttp

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
LOC_FILE = DATA_DIR / "location.json"
KEEP_SECONDS = 24 * 3600
STALE_SECONDS = 2 * 3600
UA = {"User-Agent": "HomeGofer/1.0"}
NOMINATIM = "https://nominatim.openstreetmap.org"
# Serveur principal, puis miroir : les serveurs publics Overpass sont souvent surchargés.
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://maps.mail.ru/osm/tools/overpass/api/interpreter"]
OSRM = {"foot": "https://routing.openstreetmap.de/routed-foot", "bike": "https://routing.openstreetmap.de/routed-bike",
        "car": "https://routing.openstreetmap.de/routed-car"}
GMAPS_MODE = {"foot": "walking", "bike": "bicycling", "car": "driving"}

CATEGORIES = {
    "pharmacie": ['nwr["amenity"="pharmacy"]'],
    "boulangerie": ['nwr["shop"="bakery"]'],
    "distributeur": ['nwr["amenity"="atm"]', 'nwr["amenity"="bank"]["atm"="yes"]'],
    "restaurant": ['nwr["amenity"="restaurant"]'],
    "cafe": ['nwr["amenity"="cafe"]'],
    "bar": ['nwr["amenity"~"^(bar|pub)$"]'],
    "supermarche": ['nwr["shop"~"^(supermarket|convenience)$"]'],
    "medecin": ['nwr["amenity"="doctors"]', 'nwr["healthcare"="doctor"]'],
    "hopital": ['nwr["amenity"="hospital"]'],
    "station_service": ['nwr["amenity"="fuel"]'],
    "recharge_electrique": ['nwr["amenity"="charging_station"]'],
    "parking": ['nwr["amenity"="parking"]'],
    "gare": ['nwr["railway"="station"]'],
    "metro": ['nwr["station"="subway"]', 'nwr["railway"="subway_entrance"]'],
    "arret_bus": ['nwr["highway"="bus_stop"]'],
    "poste": ['nwr["amenity"="post_office"]'],
    "toilettes": ['nwr["amenity"="toilets"]'],
    "velo_libre_service": ['nwr["amenity"="bicycle_rental"]'],
}

_nominatim_lock = asyncio.Lock()
_nominatim_last = 0.0


# ---------- stockage ----------

def save(lat: float, lon: float, accuracy: float | None, live: bool) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOC_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"lat": lat, "lon": lon, "accuracy_m": accuracy, "at": time.time(), "live": live}, f)


def load() -> dict | None:
    try:
        loc = json.loads(LOC_FILE.read_text())
    except (OSError, ValueError):
        return None
    if time.time() - loc["at"] > KEEP_SECONDS:
        purge()
        return None
    return loc


def purge() -> None:
    LOC_FILE.unlink(missing_ok=True)


def distance_m(lat1, lon1, lat2, lon2) -> float:
    r = 6371000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# ---------- services ----------

async def _get(url: str, params: dict | None = None, timeout: int = 20):
    async with aiohttp.ClientSession(headers=UA, timeout=aiohttp.ClientTimeout(total=timeout)) as http:
        async with http.get(url, params=params) as r:
            if r.status >= 400:
                raise RuntimeError(f"service de carte indisponible ({r.status})")
            return await r.json(content_type=None)


async def nominatim(path: str, params: dict):
    global _nominatim_last
    async with _nominatim_lock:  # règle d'usage de Nominatim : 1 requête par seconde
        wait = 1.1 - (time.time() - _nominatim_last)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            return await _get(f"{NOMINATIM}/{path}", {**params, "format": "jsonv2", "accept-language": "fr"})
        finally:
            _nominatim_last = time.time()


async def reverse(lat: float, lon: float) -> str:
    d = await nominatim("reverse", {"lat": lat, "lon": lon, "zoom": 18})
    return d.get("display_name", "adresse inconnue")


async def geocode(query: str, near: dict | None) -> tuple[float, float, str]:
    params = {"q": query, "limit": 1}
    if near:  # privilégie les résultats autour de la position (environ 30 km)
        params.update(viewbox=f"{near['lon'] - 0.4},{near['lat'] + 0.3},{near['lon'] + 0.4},{near['lat'] - 0.3}")
    res = await nominatim("search", params)
    if not res:
        raise ValueError(f"lieu introuvable : {query}")
    return float(res[0]["lat"]), float(res[0]["lon"]), res[0].get("display_name", query)


async def nearby(loc: dict, category: str, radius: int) -> list[dict]:
    filters = CATEGORIES.get(category)
    if not filters:
        raise ValueError(f"catégorie inconnue ; possibles : {', '.join(CATEGORIES)}")
    radius = max(100, min(radius, 5000))
    body = "".join(f'{f}(around:{radius},{loc["lat"]},{loc["lon"]});' for f in filters)
    query = f"[out:json][timeout:20];({body});out center tags 60;"
    data = None
    for server in OVERPASS:
        try:
            async with aiohttp.ClientSession(headers=UA, timeout=aiohttp.ClientTimeout(total=25)) as http:
                async with http.post(server, data={"data": query}) as r:
                    if r.status < 400 and "json" in (r.headers.get("content-type") or ""):
                        data = await r.json(content_type=None)
                        break
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            continue
    if data is None:
        raise RuntimeError("la recherche de lieux OpenStreetMap ne répond pas pour l'instant : réessaie dans une minute")
    out = []
    for el in data.get("elements", []):
        lat = el.get("lat") or (el.get("center") or {}).get("lat")
        lon = el.get("lon") or (el.get("center") or {}).get("lon")
        if lat is None:
            continue
        t = el.get("tags", {})
        addr = " ".join(x for x in (t.get("addr:housenumber"), t.get("addr:street"), t.get("addr:city")) if x)
        out.append({"nom": t.get("name") or t.get("brand") or "(sans nom)", "distance_m": round(distance_m(loc["lat"], loc["lon"], lat, lon)),
                    "horaires_osm": t.get("opening_hours"), "adresse": addr or None, "tel": t.get("phone") or t.get("contact:phone"),
                    "cuisine": t.get("cuisine"), "lat": round(lat, 6), "lon": round(lon, 6)})
    out.sort(key=lambda x: x["distance_m"])
    return out[:10]


async def route(loc: dict, dest_lat: float, dest_lon: float, mode: str) -> dict:
    mode = mode if mode in OSRM else "foot"
    url = f"{OSRM[mode]}/route/v1/driving/{loc['lon']},{loc['lat']};{dest_lon},{dest_lat}"
    d = await _get(url, {"overview": "false"})
    if d.get("code") != "Ok" or not d.get("routes"):
        raise RuntimeError("itinéraire introuvable")
    r = d["routes"][0]
    link = (f"https://www.google.com/maps/dir/?api=1&origin={loc['lat']},{loc['lon']}"
            f"&destination={dest_lat},{dest_lon}&travelmode={GMAPS_MODE[mode]}")
    return {"mode": {"foot": "à pied", "bike": "à vélo", "car": "en voiture"}[mode],
            "durée_min": round(r["duration"] / 60), "distance_km": round(r["distance"] / 1000, 2), "lien_google_maps": link}


def parse_dest(text: str) -> tuple[float, float] | None:
    parts = text.replace(" ", "").split(",")
    if len(parts) == 2:
        try:
            return float(parts[0]), float(parts[1])
        except ValueError:
            return None
    return None
