"""Consommation de l'API Claude : chaque appel est noté dans /data/usage.db, et /cout en donne une estimation.

Tarifs en dollars par million de tokens (tarifs publics Anthropic ; cache : écriture 5 min = 1,25 × l'entrée,
lecture = tarif « cache read » du modèle). À mettre à jour si les tarifs changent.
"""
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
TZ = ZoneInfo(os.environ.get("TZ", "Europe/Paris"))

PRICES = {  # entrée, sortie, lecture de cache ($ / million de tokens)
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),   # prompts < 100k tokens (au-delà : 0,50 / 2,50)
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5": (2.00, 10.00, 0.20),
}
CACHE_WRITE_FACTOR = 1.25
WEB_SEARCH_PER_1000 = 10.00
KINDS = {"chat": "conversation", "tache": "tâches planifiées", "fichier": "fichiers", "suite": "reprises",
         "mission": "missions"}


class Usage:
    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(DATA_DIR / "usage.db")
        self.db.execute("""CREATE TABLE IF NOT EXISTS calls (
            at REAL NOT NULL, kind TEXT NOT NULL, model TEXT NOT NULL,
            input INTEGER NOT NULL, output INTEGER NOT NULL, cache_read INTEGER NOT NULL,
            cache_write INTEGER NOT NULL, web_searches INTEGER NOT NULL)""")
        self.db.commit()

    def record(self, kind: str, model: str, usage) -> None:
        stu = getattr(usage, "server_tool_use", None)
        self.db.execute("INSERT INTO calls VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
            time.time(), kind, model, usage.input_tokens or 0, usage.output_tokens or 0,
            getattr(usage, "cache_read_input_tokens", 0) or 0, getattr(usage, "cache_creation_input_tokens", 0) or 0,
            (getattr(stu, "web_search_requests", 0) or 0) if stu else 0))
        self.db.commit()

    def summary(self, since: float) -> dict:
        rows = self.db.execute("SELECT kind, model, SUM(input), SUM(output), SUM(cache_read), SUM(cache_write), "
                               "SUM(web_searches), COUNT(*) FROM calls WHERE at >= ? GROUP BY kind, model",
                               (since,)).fetchall()
        out = {"total": 0.0, "calls": 0, "by_kind": {}, "cache_read": 0, "input": 0}
        for kind, model, inp, outp, cr, cw, ws, n in rows:
            p_in, p_out, p_cr = PRICES.get(model, PRICES["claude-sonnet-5-5"])
            cost = (inp * p_in + outp * p_out + cr * p_cr + cw * p_in * CACHE_WRITE_FACTOR) / 1e6 \
                + ws * WEB_SEARCH_PER_1000 / 1000
            out["total"] += cost
            out["calls"] += n
            out["cache_read"] += cr
            out["input"] += inp + cr + cw
            out["by_kind"][kind] = out["by_kind"].get(kind, 0.0) + cost
        return out


def cost_since(u: Usage, since: float, kind: str | None = None) -> float:
    q = "SELECT model, input, output, cache_read, cache_write, web_searches FROM calls WHERE at >= ?"
    args = [since]
    if kind:
        q += " AND kind = ?"
        args.append(kind)
    total = 0.0
    for model, i, o, cr, cw, ws in u.db.execute(q, args):
        p_in, p_out, p_cr = PRICES.get(model, PRICES["claude-sonnet-5-5"])
        total += (i * p_in + o * p_out + cr * p_cr + cw * p_in * CACHE_WRITE_FACTOR) / 1e6 + ws * WEB_SEARCH_PER_1000 / 1000
    return total


def report(u: Usage) -> str:
    now = datetime.now(TZ)
    day = u.summary(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    month = u.summary(now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp())

    def fmt(s: dict) -> str:
        share = f", {100 * s['cache_read'] / s['input']:.0f} % lu depuis le cache" if s["input"] else ""
        kinds = " · ".join(f"{KINDS.get(k, k)} {v:.2f} $" for k, v in sorted(s["by_kind"].items(), key=lambda x: -x[1]))
        return f"{s['total']:.2f} $ ({s['calls']} appels{share})" + (f"\n   {kinds}" if kinds else "")

    return (f"💰 Coût Claude estimé\nAujourd'hui : {fmt(day)}\nCe mois-ci : {fmt(month)}\n"
            "Bac à sable de code : gratuit utilisé avec la recherche web (activée ici) ; sinon 0,05 $/h au-delà de "
            "1 550 h gratuites par mois.\n"
            "(estimation d'après les tarifs publics ; la facture exacte est sur console.anthropic.com)")
