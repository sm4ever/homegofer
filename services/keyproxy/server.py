"""Proxy de clé HomeGofer : seul conteneur qui connaît la clé Claude.

Le bot appelle http://keyproxy:8080/v1/messages avec une fausse clé ; le proxy la remplace par la vraie
(lue dans /run/secrets/anthropic_api_key) et transmet à api.anthropic.com. Seules les routes utiles sont permises.
"""
import logging
import os
import re

import aiohttp
from aiohttp import web

logging.basicConfig(level=logging.INFO, format="%(asctime)s keyproxy %(levelname)s %(message)s")
log = logging.getLogger("keyproxy")

UPSTREAM = "https://api.anthropic.com"
KEY_FILE = os.environ.get("ANTHROPIC_KEY_FILE", "/run/secrets/anthropic_api_key")
# Routes permises, par méthode : messages, et l'API Files pour le bac à sable de code (envoyer un fichier,
# lire les métadonnées et le contenu d'un fichier généré, le supprimer). Pas de liste des fichiers.
ALLOWED = {
    "POST": re.compile(r"^/v1/(messages(/count_tokens)?|files)$"),
    "GET": re.compile(r"^/v1/files/file_[A-Za-z0-9_-]+(/content)?$"),
    "DELETE": re.compile(r"^/v1/files/file_[A-Za-z0-9_-]+$"),
}
# En-têtes transmis tels quels ; tout le reste (dont la fausse clé) est ignoré.
PASS_HEADERS = {"content-type", "anthropic-version", "anthropic-beta", "accept", "user-agent"}
PASS_HEADERS_PREFIX = ("x-stainless-",)


def load_key() -> str:
    with open(KEY_FILE, encoding="utf-8") as f:
        key = f.read().strip()
    if not key.startswith("sk-ant-"):
        raise SystemExit("clé Claude absente ou invalide dans le fichier secret")
    return key


async def forward(request: web.Request) -> web.StreamResponse:
    rule = ALLOWED.get(request.method)
    if not rule or not rule.match(request.path):
        log.warning("refusé : %s %s", request.method, request.path)
        return web.json_response({"error": "route non autorisée par le proxy"}, status=403)
    headers = {k: v for k, v in request.headers.items()
               if k.lower() in PASS_HEADERS or k.lower().startswith(PASS_HEADERS_PREFIX)}
    headers["x-api-key"] = request.app["key"]
    body = await request.read()
    session: aiohttp.ClientSession = request.app["http"]
    async with session.request(request.method, UPSTREAM + request.path_qs, data=body or None, headers=headers) as up:
        resp = web.StreamResponse(status=up.status)
        for k, v in up.headers.items():
            if k.lower() in ("content-type", "content-disposition", "request-id", "retry-after", "x-should-retry") \
                    or k.lower().startswith("anthropic-"):
                resp.headers[k] = v
        await resp.prepare(request)
        async for chunk in up.content.iter_any():  # compatible avec le streaming
            await resp.write(chunk)
        await resp.write_eof()
    log.info("%s -> %d", request.path, up.status)
    return resp


async def on_startup(app: web.Application) -> None:
    app["key"] = load_key()
    app["http"] = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=900))
    log.info("proxy prêt (clé chargée, routes autorisées : /v1/messages, /v1/files)")


async def on_cleanup(app: web.Application) -> None:
    await app["http"].close()


def main() -> None:
    app = web.Application(client_max_size=40 * 1024 * 1024)
    app.router.add_route("*", "/{tail:.*}", forward)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    web.run_app(app, host="0.0.0.0", port=8080, access_log=None)


if __name__ == "__main__":
    main()
