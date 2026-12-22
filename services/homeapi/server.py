"""homeapi : seul conteneur qui connaît les clés des services du serveur (Jellyseerr, Sonarr, Radarr, SABnzbd).

Le bot n'appelle que les quelques routes ci-dessous ; aucune route générique, aucune suppression possible.
Lecture : recherche de films/séries, sorties à venir, derniers ajouts, téléchargements en cours.
Action  : demander un film ou une série (Jellyseerr), envoyer une notification (ntfy).
"""
import json
import logging
import os
from datetime import datetime, timedelta, timezone

import aiohttp
from aiohttp import web

logging.basicConfig(level=logging.INFO, format="%(asctime)s homeapi %(levelname)s %(message)s")
log = logging.getLogger("homeapi")

KEYS_FILE = os.environ.get("HOMEAPI_KEYS_FILE", "/run/secrets/homeapi_keys")
SERPAPI_KEY_FILE = os.environ.get("SERPAPI_KEY_FILE", "/run/secrets/serpapi_key")
NTFY_TOKEN_FILE = os.environ.get("NTFY_TOKEN_FILE", "/run/secrets/ntfy_token")
SERPAPI = "https://serpapi.com"
CLASSES = {"economy": "1", "premium": "2", "business": "3", "first": "4"}
STOPS = {"any": "0", "nonstop": "1", "max1": "2", "max2": "3"}
HOST = os.environ.get("SERVICES_HOST", "localhost")
JELLYSEERR = os.environ.get("JELLYSEERR_URL", f"http://{HOST}:5055")
SONARR = os.environ.get("SONARR_URL", f"http://{HOST}:8989")
RADARR = os.environ.get("RADARR_URL", f"http://{HOST}:7878")
SABNZBD = os.environ.get("SABNZBD_URL", f"http://{HOST}:8081")
QBITTORRENT = os.environ.get("QBITTORRENT_URL", f"http://{HOST}:8080")
NTFY = os.environ.get("NTFY_URL", f"http://{HOST}:8095")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "homegofer")

STATUS = {1: "inconnu", 2: "demandé", 3: "en cours", 4: "en partie disponible", 5: "disponible", 6: "supprimé"}


class Upstream(Exception):
    pass


async def get_json(app, url, params=None, headers=None):
    async with app["http"].get(url, params=params, headers=headers) as r:
        if r.status >= 400:
            raise Upstream(f"{url.split('/api')[0]} a répondu {r.status}")
        return await r.json(content_type=None)


def seerr_headers(app):
    return {"X-Api-Key": app["keys"]["jellyseerr"]}


# ---------- films et séries ----------

async def media_search(request):
    q = request.query.get("q", "").strip()
    if not q:
        return web.json_response({"error": "q manquant"}, status=400)
    data = await get_json(request.app, f"{JELLYSEERR}/api/v1/search",
                          {"query": q, "page": "1", "language": "fr"}, seerr_headers(request.app))
    out = []
    for r in data.get("results", []):
        if r.get("mediaType") not in ("movie", "tv"):
            continue
        status = (r.get("mediaInfo") or {}).get("status", 1)
        out.append({
            "type": "film" if r["mediaType"] == "movie" else "série",
            "media_type": r["mediaType"],
            "tmdb_id": r["id"],
            "titre": r.get("title") or r.get("name"),
            "titre_original": r.get("originalTitle") or r.get("originalName"),
            "année": (r.get("releaseDate") or r.get("firstAirDate") or "")[:4],
            "statut": STATUS.get(status, str(status)),
            "résumé": (r.get("overview") or "")[:240],
        })
        if len(out) >= 8:
            break
    return web.json_response({"results": out})


async def media_request(request):
    body = await request.json()
    media_type = body.get("media_type")
    tmdb_id = body.get("tmdb_id")
    if media_type not in ("movie", "tv") or not isinstance(tmdb_id, int):
        return web.json_response({"error": "media_type (movie|tv) et tmdb_id (entier) requis"}, status=400)
    payload = {"mediaType": media_type, "mediaId": tmdb_id}
    if media_type == "tv":
        seasons = body.get("seasons", "all")
        payload["seasons"] = seasons if seasons == "all" else [int(s) for s in seasons]
    async with request.app["http"].post(f"{JELLYSEERR}/api/v1/request", json=payload,
                                        headers=seerr_headers(request.app)) as r:
        data = await r.json(content_type=None)
        if r.status >= 400:
            msg = data.get("message") if isinstance(data, dict) else None
            return web.json_response({"ok": False, "error": msg or f"Jellyseerr a répondu {r.status}"}, status=400)
    log.info("demande Jellyseerr %s %s -> %s", media_type, tmdb_id, data.get("status"))
    return web.json_response({"ok": True, "statut": {1: "en attente de validation", 2: "approuvée",
                                                      3: "refusée"}.get(data.get("status"), "envoyée")})


async def media_upcoming(request):
    days = min(int(request.query.get("days", "7")), 31)
    start = datetime.now(timezone.utc).date()
    params = {"start": start.isoformat(), "end": (start + timedelta(days=days)).isoformat()}
    out = []
    eps = await get_json(request.app, f"{SONARR}/api/v3/calendar", {**params, "includeSeries": "true"},
                         {"X-Api-Key": request.app["keys"]["sonarr"]})
    for e in eps:
        out.append({"type": "épisode", "date": (e.get("airDateUtc") or e.get("airDate") or "")[:16],
                    "titre": f"{e.get('series', {}).get('title', '?')} S{e.get('seasonNumber', 0):02d}E{e.get('episodeNumber', 0):02d}"
                             f" · {e.get('title', '')}",
                    "déjà_téléchargé": e.get("hasFile", False)})
    movies = await get_json(request.app, f"{RADARR}/api/v3/calendar", params,
                            {"X-Api-Key": request.app["keys"]["radarr"]})
    for m in movies:
        for key, label in (("digitalRelease", "sortie numérique"), ("physicalRelease", "sortie physique"),
                           ("inCinemas", "au cinéma")):
            if m.get(key) and params["start"] <= m[key][:10] <= params["end"]:
                out.append({"type": f"film ({label})", "date": m[key][:10], "titre": f"{m.get('title')} ({m.get('year')})",
                            "déjà_téléchargé": m.get("hasFile", False)})
    out.sort(key=lambda x: x["date"])
    return web.json_response({"du": params["start"], "au": params["end"], "items": out[:60]})


async def media_recent(request):
    out = []
    hist = await get_json(request.app, f"{SONARR}/api/v3/history",
                          {"pageSize": "15", "sortKey": "date", "sortDirection": "descending", "eventType": "3",
                           "includeSeries": "true", "includeEpisode": "true"},
                          {"X-Api-Key": request.app["keys"]["sonarr"]})
    for h in hist.get("records", []):
        ep = h.get("episode") or {}
        out.append({"date": h.get("date", "")[:16], "type": "épisode",
                    "titre": f"{(h.get('series') or {}).get('title', '?')} S{ep.get('seasonNumber', 0):02d}E{ep.get('episodeNumber', 0):02d}"})
    hist = await get_json(request.app, f"{RADARR}/api/v3/history",
                          {"pageSize": "15", "sortKey": "date", "sortDirection": "descending", "eventType": "3",
                           "includeMovie": "true"},
                          {"X-Api-Key": request.app["keys"]["radarr"]})
    for h in hist.get("records", []):
        mv = h.get("movie") or {}
        out.append({"date": h.get("date", "")[:16], "type": "film", "titre": f"{mv.get('title', '?')} ({mv.get('year', '')})"})
    out.sort(key=lambda x: x["date"], reverse=True)
    return web.json_response({"items": out[:20]})


# ---------- téléchargements ----------

async def downloads(request):
    res = {}
    try:
        q = await get_json(request.app, f"{SABNZBD}/api",
                           {"mode": "queue", "output": "json", "apikey": request.app["keys"]["sabnzbd"]})
        queue = q.get("queue", {})
        res["sabnzbd"] = {"statut": queue.get("status"), "vitesse": queue.get("speed"), "reste": queue.get("timeleft"),
                          "fichiers": [{"nom": s.get("filename"), "progression": f"{s.get('percentage')} %",
                                        "reste": s.get("timeleft"), "statut": s.get("status")}
                                       for s in queue.get("slots", [])[:10]]}
        h = await get_json(request.app, f"{SABNZBD}/api",
                           {"mode": "history", "limit": "5", "output": "json", "apikey": request.app["keys"]["sabnzbd"]})
        res["sabnzbd"]["derniers_terminés"] = [{"nom": s.get("name"), "statut": s.get("status"),
                                                "erreur": s.get("fail_message") or None}
                                               for s in h.get("history", {}).get("slots", [])]
    except Exception as exc:
        res["sabnzbd"] = {"erreur": str(exc)[:200]}
    try:
        torrents = await get_json(request.app, f"{QBITTORRENT}/api/v2/torrents/info",
                                  {"sort": "added_on", "reverse": "true", "limit": "15"})
        res["qbittorrent"] = [{"nom": t.get("name"), "progression": f"{round(t.get('progress', 0) * 100)} %",
                               "état": t.get("state"), "vitesse_ko_s": round(t.get("dlspeed", 0) / 1024),
                               "reste_min": round(t["eta"] / 60) if 0 < t.get("eta", 0) < 8640000 else None}
                              for t in torrents]
    except Exception as exc:
        res["qbittorrent"] = {"erreur": str(exc)[:200]}
    return web.json_response(res)


# ---------- notification ----------

async def notify(request):
    body = await request.json()
    message = str(body.get("message", "")).strip()[:2000]
    if not message:
        return web.json_response({"error": "message vide"}, status=400)
    priority = str(body.get("priority", "default"))
    if priority not in ("min", "low", "default", "high", "urgent"):
        priority = "default"
    headers = {"Priority": priority, "Tags": "robot"}
    if request.app["keys"].get("ntfy"):  # ntfy refuse tout sans identifiant (deny-all)
        headers["Authorization"] = f"Bearer {request.app['keys']['ntfy']}"
    # Titre passé en paramètre de requête : les en-têtes HTTP ne transportent pas bien les accents.
    params = {"title": str(body.get("title") or "HomeGofer")[:120]}
    async with request.app["http"].post(f"{NTFY}/{NTFY_TOPIC}", data=message.encode(), headers=headers,
                                        params=params) as r:
        if r.status >= 400:
            return web.json_response({"ok": False, "error": f"ntfy a répondu {r.status}"}, status=400)
    log.info("notification envoyée (priorité %s)", priority)
    return web.json_response({"ok": True})


# ---------- vols (Google Flights via SerpApi) ----------
# SerpApi met la clé dans l'URL : aucune URL n'est jamais journalisée, et les erreurs sont réécrites sans elle.

async def serp_get(app, path: str, params: dict) -> dict:
    key = app["keys"].get("serpapi")
    if not key:
        raise Upstream("recherche de vols non configurée (clé SerpApi absente)")
    try:
        async with app["http"].get(f"{SERPAPI}{path}", params={**params, "api_key": key},
                                   timeout=aiohttp.ClientTimeout(total=60)) as r:
            data = await r.json(content_type=None)
            status = r.status
    except Exception as exc:
        raise Upstream(f"SerpApi injoignable ({type(exc).__name__})") from None
    if status >= 400 or (isinstance(data, dict) and data.get("error")):
        msg = data.get("error") if isinstance(data, dict) else ""
        raise Upstream(f"SerpApi : {str(msg).replace(key, '<clé>')[:200] or status}")
    return data


def _leg(f: dict) -> dict:
    dep, arr = f.get("departure_airport", {}), f.get("arrival_airport", {})
    return {"vol": f"{f.get('airline', '?')} {f.get('flight_number', '')}".strip(),
            "de": f"{dep.get('id', '?')} {dep.get('time', '')}", "à": f"{arr.get('id', '?')} {arr.get('time', '')}",
            "durée_min": f.get("duration")}


def _option(o: dict) -> dict:
    legs = o.get("flights", [])
    co2 = o.get("carbon_emissions") or {}
    return {"prix_eur": o.get("price"), "compagnies": sorted({l.get("airline", "?") for l in legs}),
            "durée_totale_min": o.get("total_duration"), "escales": len(o.get("layovers") or []),
            "escales_détail": [f"{l.get('id', '?')} ({l.get('duration', '?')} min)" for l in o.get("layovers") or []],
            "segments": [_leg(l) for l in legs],
            "co2_kg": round(co2["this_flight"] / 1000) if co2.get("this_flight") else None,
            "co2_vs_habituel_pct": co2.get("difference_percent"),
            "departure_token": o.get("departure_token")}


async def flights_search(request):
    q = request.query
    for field in ("from", "to", "date"):
        if not q.get(field):
            return web.json_response({"error": f"{field} manquant"}, status=400)
    params = {"engine": "google_flights", "departure_id": q["from"].upper().replace(" ", ""),
              "arrival_id": q["to"].upper().replace(" ", ""), "outbound_date": q["date"],
              "currency": "EUR", "hl": "fr", "gl": "fr", "adults": q.get("adults", "1"),
              "travel_class": CLASSES.get(q.get("class", "economy"), "1"), "stops": STOPS.get(q.get("stops", "any"), "0")}
    if q.get("return_date"):
        params.update(type="1", return_date=q["return_date"])
    else:
        params["type"] = "2"
    if q.get("max_price"):
        params["max_price"] = q["max_price"]
    if q.get("departure_token"):  # 2e appel d'un aller-retour : vols retour pour l'aller choisi
        params["departure_token"] = q["departure_token"]
    data = await serp_get(request.app, "/search.json", params)
    options = [_option(o) for o in (data.get("best_flights") or []) + (data.get("other_flights") or [])]
    options.sort(key=lambda o: (o["prix_eur"] is None, o["prix_eur"] or 0))
    insights = data.get("price_insights") or {}
    log.info("recherche de vols : %d options", len(options))
    return web.json_response({
        "options": options[:8],
        "niveau_de_prix": insights.get("price_level"),
        "prix_le_plus_bas": insights.get("lowest_price"),
        "fourchette_habituelle_eur": insights.get("typical_price_range"),
        "lien_google_flights": (data.get("search_metadata") or {}).get("google_flights_url"),
    })


async def flights_quota(request):
    """Compte SerpApi : quota du forfait et recherches restantes (cet appel n'est pas décompté)."""
    data = await serp_get(request.app, "/account.json", {})
    return web.json_response({"forfait": data.get("plan_name"), "recherches_par_mois": data.get("searches_per_month"),
                              "utilisées_ce_mois": data.get("this_month_usage"),
                              "restantes": data.get("plan_searches_left") if data.get("plan_searches_left") is not None
                              else data.get("total_searches_left")})


@web.middleware
async def errors(request, handler):
    try:
        return await handler(request)
    except Upstream as exc:
        return web.json_response({"error": str(exc)}, status=502)
    except (aiohttp.ClientError, TimeoutError) as exc:
        log.warning("service injoignable : %s", exc)
        return web.json_response({"error": f"service injoignable : {type(exc).__name__}"}, status=502)


async def on_startup(app):
    with open(KEYS_FILE, encoding="utf-8") as f:
        app["keys"] = json.load(f)
    missing = {"jellyseerr", "sonarr", "radarr", "sabnzbd"} - set(app["keys"])
    if missing:
        raise SystemExit(f"clés manquantes : {', '.join(sorted(missing))}")
    if os.path.exists(SERPAPI_KEY_FILE):  # facultatif : sans clé, la recherche de vols est simplement désactivée
        with open(SERPAPI_KEY_FILE, encoding="utf-8") as f:
            app["keys"]["serpapi"] = f.read().strip()
    if os.path.exists(NTFY_TOKEN_FILE):  # jeton ntfy en écriture seule sur NTFY_TOPIC
        with open(NTFY_TOKEN_FILE, encoding="utf-8") as f:
            app["keys"]["ntfy"] = f.read().strip()
    app["http"] = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
    log.info("homeapi prêt (%s)", ", ".join(sorted(app["keys"])))


async def on_cleanup(app):
    await app["http"].close()


def main():
    app = web.Application(middlewares=[errors])
    app.router.add_get("/media/search", media_search)
    app.router.add_post("/media/request", media_request)
    app.router.add_get("/media/upcoming", media_upcoming)
    app.router.add_get("/media/recent", media_recent)
    app.router.add_get("/downloads", downloads)
    app.router.add_post("/notify", notify)
    app.router.add_get("/flights/search", flights_search)
    app.router.add_get("/flights/quota", flights_quota)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    web.run_app(app, host="0.0.0.0", port=8080, access_log=None)


if __name__ == "__main__":
    main()
