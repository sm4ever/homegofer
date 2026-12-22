"""Suivi des colis et des abonnements, alimenté par un scan quotidien de Gmail (lecture seule, modèle Haiku).

data/tracking.db : colis (transporteur, numéro, marchand, statut, date prévue) et abonnements (montant, période,
prochain renouvellement). Une alerte part 3 jours avant chaque renouvellement (une seule fois par échéance).
Le contenu des mails est une donnée externe : rien n'est exécuté à partir d'eux, on ne fait qu'enregistrer.
"""
from __future__ import annotations

import os
import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
TZ = ZoneInfo(os.environ.get("TZ", "Europe/Paris"))
ALERT_DAYS = 3
DONE_STATUSES = ("livré", "livre", "delivered", "remis", "annulé", "annule")


class Tracking:
    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(DATA_DIR / "tracking.db")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS packages (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
                carrier TEXT, number TEXT, merchant TEXT, item TEXT, status TEXT, eta TEXT, updated REAL NOT NULL,
                UNIQUE(chat_id, carrier, number));
            CREATE TABLE IF NOT EXISTS subscriptions (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
                name TEXT NOT NULL, amount REAL, currency TEXT, period TEXT, next_renewal TEXT, alerted_for TEXT,
                updated REAL NOT NULL, UNIQUE(chat_id, name));""")
        self.db.commit()

    def upsert_package(self, chat_id: int, carrier: str, number: str, merchant: str = "", item: str = "",
                       status: str = "", eta: str = "") -> str:
        number = (number or "").strip().replace(" ", "")
        if not number:
            raise ValueError("numéro de suivi manquant")
        self.db.execute("""INSERT INTO packages (chat_id, carrier, number, merchant, item, status, eta, updated)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(chat_id, carrier, number) DO UPDATE SET
            merchant = COALESCE(NULLIF(excluded.merchant, ''), merchant), item = COALESCE(NULLIF(excluded.item, ''), item),
            status = COALESCE(NULLIF(excluded.status, ''), status), eta = COALESCE(NULLIF(excluded.eta, ''), eta),
            updated = excluded.updated""",
                        (chat_id, (carrier or "?").strip(), number, merchant, item, status, eta, time.time()))
        self.db.commit()
        return "colis enregistré"

    def upsert_subscription(self, chat_id: int, name: str, amount: float | None = None, currency: str = "EUR",
                            period: str = "", next_renewal: str = "") -> str:
        if next_renewal:
            date.fromisoformat(next_renewal)  # AAAA-MM-JJ obligatoire
        self.db.execute("""INSERT INTO subscriptions (chat_id, name, amount, currency, period, next_renewal, updated)
            VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(chat_id, name) DO UPDATE SET
            amount = COALESCE(excluded.amount, amount), currency = COALESCE(NULLIF(excluded.currency, ''), currency),
            period = COALESCE(NULLIF(excluded.period, ''), period),
            next_renewal = COALESCE(NULLIF(excluded.next_renewal, ''), next_renewal), updated = excluded.updated""",
                        (chat_id, name.strip(), amount, currency, period, next_renewal, time.time()))
        self.db.commit()
        return "abonnement enregistré"

    def remove(self, chat_id: int, kind: str, item_id: int) -> bool:
        table = "packages" if kind == "colis" else "subscriptions"
        cur = self.db.execute(f"DELETE FROM {table} WHERE id = ? AND chat_id = ?", (item_id, chat_id))
        self.db.commit()
        return cur.rowcount > 0

    def packages(self, chat_id: int, include_done: bool = False) -> list[dict]:
        cutoff = time.time() - 30 * 86400
        rows = [dict(r) for r in self.db.execute("SELECT * FROM packages WHERE chat_id = ? AND updated > ? "
                                                 "ORDER BY updated DESC", (chat_id, cutoff))]
        return [r for r in rows if include_done or not any(s in (r["status"] or "").lower() for s in DONE_STATUSES)]

    def subscriptions(self, chat_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM subscriptions WHERE chat_id = ? "
                                                 "ORDER BY next_renewal IS NULL, next_renewal", (chat_id,))]

    def due_alerts(self, chat_id: int) -> list[dict]:
        """Abonnements renouvelés dans 3 jours ou moins, pas encore signalés pour cette échéance."""
        today = datetime.now(TZ).date()
        out = []
        for s in self.subscriptions(chat_id):
            if not s["next_renewal"] or s["alerted_for"] == s["next_renewal"]:
                continue
            d = date.fromisoformat(s["next_renewal"])
            if today <= d <= today + timedelta(days=ALERT_DAYS):
                out.append(s)
                self.db.execute("UPDATE subscriptions SET alerted_for = ? WHERE id = ?", (s["next_renewal"], s["id"]))
        self.db.commit()
        return out


def fmt_package(p: dict) -> str:
    bits = [p.get("merchant") or "", p.get("item") or ""]
    what = " · ".join(b for b in bits if b) or "colis"
    eta = f", prévu {p['eta']}" if p.get("eta") else ""
    return f"📦 #{p['id']} {what} — {p['carrier']} {p['number']} : {p.get('status') or 'statut inconnu'}{eta}"


def fmt_sub(s: dict) -> str:
    amount = f"{s['amount']:.2f} {s['currency'] or ''}".strip() if s.get("amount") is not None else "montant ?"
    nxt = f", prochain le {date.fromisoformat(s['next_renewal']):%d/%m/%Y}" if s.get("next_renewal") else ""
    return f"🔁 #{s['id']} {s['name']} — {amount}{(' / ' + s['period']) if s.get('period') else ''}{nxt}"
