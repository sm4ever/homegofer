"""Budget : dépenses et revenus de l'utilisateur, sans aucun accès bancaire direct.

Sources : mails de banque, reçus et factures (scan quotidien Haiku, lecture seule) et import d'un relevé CSV.
data/budget.db ; catégories par mots-clés (modifiables par l'agent) ; /budget pour le mois ; alertes : montant
inhabituel, doublon probable, nouvelle dépense récurrente.
"""
from __future__ import annotations

import csv
import hashlib
import io
import os
import re
import sqlite3
import statistics
import time
from datetime import date, datetime, timedelta
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
RULES = {
    "courses": r"carrefour|leclerc|auchan|lidl|monoprix|franprix|intermarch|casino|picard|aldi|super ?u\b|biocoop",
    "restaurants": r"restau|uber ?eats|deliveroo|mcdo|burger|kfc|starbucks|boulang|pizza|sushi|café|bistro",
    "transport": r"sncf|ratp|navigo|uber\b|bolt|heetch|blablacar|total ?energies|esso|shell|bp\b|péage|parking|vinci",
    "voyage": r"air ?france|easyjet|ryanair|vueling|ita airways|booking|airbnb|hotel|hôtel|trainline",
    "logement": r"loyer|edf|engie|eau\b|veolia|suez|assurance hab|syndic|free mobile|sfr|orange|bouygues|free\b",
    "abonnements": r"netflix|spotify|deezer|disney|prime video|amazon prime|apple\.com|google|icloud|youtube|canal|openai|anthropic",
    "achats": r"amazon|fnac|darty|boulanger|ikea|decathlon|zalando|shein|aliexpress|cdiscount|leroy merlin",
    "santé": r"pharmacie|médecin|docteur|doctolib|mutuelle|dentiste|opticien|laborato",
    "banque": r"frais|commission|cotisation carte|agios",
    "revenus": r"salaire|virement reçu|remboursement|caf\b|pôle emploi|france travail",
}


def categorize(label: str, amount: float) -> str:
    low = (label or "").lower()
    if amount > 0 and not re.search(RULES["revenus"], low):
        return "revenus"
    for cat, rx in RULES.items():
        if re.search(rx, low):
            return cat
    return "autres"


class Budget:
    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(DATA_DIR / "budget.db")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS tx (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, day TEXT NOT NULL,
                amount REAL NOT NULL, label TEXT NOT NULL, category TEXT NOT NULL, source TEXT, ref TEXT, added REAL NOT NULL,
                UNIQUE(chat_id, ref));
            CREATE TABLE IF NOT EXISTS alerts (chat_id INTEGER, key TEXT, at REAL, PRIMARY KEY (chat_id, key));""")
        self.db.commit()

    def add(self, chat_id: int, day: str, amount: float, label: str, source: str = "", ref: str = "",
            category: str = "") -> bool:
        date.fromisoformat(day)
        ref = ref or hashlib.sha1(f"{day}|{amount:.2f}|{label.lower().strip()}".encode()).hexdigest()[:16]
        cat = category or categorize(label, float(amount))
        cur = self.db.execute("INSERT OR IGNORE INTO tx (chat_id, day, amount, label, category, source, ref, added) "
                              "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                              (chat_id, day, round(float(amount), 2), label.strip()[:120], cat, source, ref, time.time()))
        self.db.commit()
        return cur.rowcount > 0

    def recategorize(self, chat_id: int, tx_id: int, category: str) -> bool:
        cur = self.db.execute("UPDATE tx SET category = ? WHERE id = ? AND chat_id = ?", (category, tx_id, chat_id))
        self.db.commit()
        return cur.rowcount > 0

    def import_csv(self, chat_id: int, data: bytes) -> dict:
        """Relevé bancaire CSV (formats français courants) : colonnes date, libellé, montant ou débit/crédit."""
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:  # beaucoup de banques exportent en Windows-1252 / Latin-1
            text = data.decode("cp1252", errors="replace")
        lines = [l for l in text.splitlines() if l.strip()]
        start = next((i for i, l in enumerate(lines) if re.search(r"date", l, re.I) and
                      re.search(r"libell|label|description|opération|operation", l, re.I)), 0)
        body = "\n".join(lines[start:])
        dialect = csv.Sniffer().sniff(body[:2000], delimiters=";,\t")
        rows = list(csv.DictReader(io.StringIO(body), dialect=dialect))
        if not rows:
            raise ValueError("relevé vide ou format non reconnu")
        cols = {c.lower(): c for c in rows[0].keys() if c}
        def find(*pats):
            return next((orig for low, orig in cols.items() if any(p in low for p in pats)), None)
        c_date = find("date op", "date")
        c_label = find("libell", "label", "description", "opération", "operation")
        c_amount, c_debit, c_credit = find("montant", "amount"), find("débit", "debit"), find("crédit", "credit")
        if not c_date or not c_label or not (c_amount or c_debit):
            raise ValueError(f"colonnes non reconnues : {list(cols)}")
        def num(v):
            v = (v or "").replace("\xa0", "").replace(" ", "").replace("€", "").replace("EUR", "")
            if not v:
                return 0.0
            if "," in v and "." in v:
                v = v.replace(".", "")
            return float(v.replace(",", "."))
        def day(v):
            v = (v or "").strip()
            for fmt in ("%d/%m/%Y", "%d/%m/%y", "%Y-%m-%d", "%d-%m-%Y", "%d.%m.%Y"):
                try:
                    return datetime.strptime(v, fmt).date().isoformat()
                except ValueError:
                    pass
            raise ValueError(f"date illisible : {v}")
        added = skipped = 0
        seen: dict[tuple, int] = {}
        for r in rows:
            try:
                amount = num(r.get(c_amount)) if c_amount else num(r.get(c_credit)) - abs(num(r.get(c_debit)))
                if amount == 0:
                    continue
                d, lab = day(r.get(c_date)), (r.get(c_label) or "?").strip()
                k = (d, round(amount, 2), lab.lower())
                seen[k] = seen.get(k, 0) + 1  # 2 lignes identiques dans un relevé = 2 opérations (double débit)
                ref = hashlib.sha1(f"{d}|{amount:.2f}|{lab.lower()}#{seen[k]}".encode()).hexdigest()[:16]
                if self.add(chat_id, d, amount, lab, "csv", ref):
                    added += 1
                else:
                    skipped += 1
            except ValueError:
                skipped += 1
        return {"ajoutees": added, "ignorees_ou_deja_presentes": skipped}

    def month(self, chat_id: int, ym: str | None = None) -> dict:
        ym = ym or datetime.now().strftime("%Y-%m")
        rows = [dict(r) for r in self.db.execute("SELECT * FROM tx WHERE chat_id = ? AND substr(day, 1, 7) = ?", (chat_id, ym))]
        spent = {}
        for r in rows:
            if r["amount"] < 0:
                spent[r["category"]] = spent.get(r["category"], 0) + -r["amount"]
        income = sum(r["amount"] for r in rows if r["amount"] > 0)
        top = sorted((r for r in rows if r["amount"] < 0), key=lambda r: r["amount"])[:5]
        return {"mois": ym, "depenses_total": round(sum(spent.values()), 2), "revenus": round(income, 2),
                "par_categorie": {k: round(v, 2) for k, v in sorted(spent.items(), key=lambda x: -x[1])},
                "plus_grosses": [{"id": r["id"], "jour": r["day"], "libelle": r["label"], "montant": r["amount"]} for r in top],
                "nb_operations": len(rows)}

    def anomalies(self, chat_id: int) -> list[str]:
        """Montant inhabituel, doublon probable, nouvelle dépense récurrente (chacune signalée une seule fois)."""
        since = (date.today() - timedelta(days=100)).isoformat()
        rows = [dict(r) for r in self.db.execute("SELECT * FROM tx WHERE chat_id = ? AND day >= ? AND amount < 0 "
                                                 "ORDER BY day", (chat_id, since))]
        recent = [r for r in rows if r["day"] >= (date.today() - timedelta(days=7)).isoformat()]
        out = []
        for r in recent:
            same = [-x["amount"] for x in rows if x["category"] == r["category"] and x["id"] != r["id"]]
            if len(same) >= 5 and -r["amount"] > 50 and -r["amount"] > 3 * statistics.median(same):
                out.append((f"inhabituel:{r['id']}", f"💸 Dépense inhabituelle : {r['label']} {-r['amount']:.2f} € le "
                                                     f"{r['day']} (d'habitude ~{statistics.median(same):.0f} € en {r['category']})."))
            for x in rows:
                if x["id"] < r["id"] and x["label"].lower() == r["label"].lower() and abs(x["amount"] - r["amount"]) < 0.01 \
                        and abs((date.fromisoformat(r["day"]) - date.fromisoformat(x["day"])).days) <= 3:
                    out.append((f"doublon:{r['id']}", f"⚠️ Doublon possible : {r['label']} {-r['amount']:.2f} € le "
                                                     f"{x['day']} et le {r['day']}."))
            key = re.sub(r"\d+", "", r["label"].lower()).strip()[:30]
            months = {x["day"][:7] for x in rows if re.sub(r"\d+", "", x["label"].lower()).strip()[:30] == key
                      and abs(x["amount"] - r["amount"]) <= max(1, 0.1 * -r["amount"])}
            if len(months) == 2 and r["category"] != "abonnements":
                out.append((f"recurrent:{key}", f"🔁 Nouvelle dépense récurrente ? {r['label']} ~{-r['amount']:.2f} € "
                                               f"sur {len(months)} mois de suite."))
        msgs = []
        for k, m in out:
            if self.db.execute("INSERT OR IGNORE INTO alerts VALUES (?, ?, ?)", (chat_id, k, time.time())).rowcount:
                msgs.append(m)
        self.db.commit()
        return msgs


def fmt_month(m: dict) -> str:
    lines = [f"💶 Budget {m['mois']} : {m['depenses_total']:.2f} € dépensés"
             + (f", {m['revenus']:.2f} € reçus" if m["revenus"] else "") + f" ({m['nb_operations']} opérations)"]
    lines += [f"• {k} : {v:.2f} €" for k, v in m["par_categorie"].items()]
    if m["plus_grosses"]:
        lines.append("Plus grosses : " + " · ".join(f"{t['libelle'][:25]} {-t['montant']:.0f} €" for t in m["plus_grosses"][:3]))
    return "\n".join(lines)
