"""Client du service pcbridge (PC Windows) et outil « pc » du bot."""
from __future__ import annotations

import os
from pathlib import Path

import aiohttp

PCBRIDGE = os.environ.get("PCBRIDGE_URL", "http://localhost:6084")
_TOKEN_FILE = Path(os.environ.get("PCBRIDGE_TOKEN_FILE", "/run/secrets/pcbridge_token"))


def _headers() -> dict:
    try:
        return {"X-Bridge-Token": _TOKEN_FILE.read_text().strip()}
    except OSError:
        return {}


async def bridge(path: str, payload: dict | None = None, method: str = "POST", timeout: float = 60) -> tuple[int, dict]:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as http:
            async with http.request(method, f"{PCBRIDGE}{path}", json=payload, headers=_headers()) as r:
                return r.status, await r.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, OSError) as exc:
        return 502, {"error": f"service pcbridge injoignable ({type(exc).__name__})"}


def describe_status(s: dict) -> str:
    if not s.get("joignable"):
        return "💤 PC injoignable (en veille ou éteint). /pc on pour le réveiller."
    gpu = s.get("gpu") or {}
    lines = [f"🖥️ {s.get('hostname', 'PC')} allumé" + (" — session verrouillée 🔒" if s.get("locked") else ""),
             f"Inactif depuis {int(s.get('idle_seconds', 0)) // 60} min" if s.get("idle_seconds") is not None else ""]
    if gpu:
        lines.append(f"GPU : {gpu.get('name', '?')} {gpu.get('util_percent', '?')} %, "
                     f"{gpu.get('mem_used_mb', '?')}/{gpu.get('mem_total_mb', '?')} Mo")
    lines.append("Whisper : " + ("actif ✅" if s.get("whisper_running") else "arrêté"))
    if s.get("woken_by_homegofer"):
        lines.append("Réveillé par moi : remise en veille après 30 min sans usage.")
    return "\n".join(x for x in lines if x)
