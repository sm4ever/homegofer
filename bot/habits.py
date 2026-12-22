"""Mémoire qui apprend : HomeGofer note ce qui se répète (actions maison, demandes, tâches créées) et, chaque
dimanche, Haiku propose au plus 3 automatisations. Rien n'est créé sans « Accepter » ; « Refuser » ne repropose
jamais la même idée. /oublie liste les habitudes acceptées et en supprime une (avec sa tâche).

Journal d'événements : data/events.db, gardé 45 jours, jamais envoyé ailleurs qu'au modèle pour l'analyse.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
TZ = ZoneInfo(os.environ.get("TZ", "Europe/Paris"))
KEEP = 45 * 86400

PROMPT = ("Analyse des habitudes de l'utilisateur (ne lui écris rien d'autre que le JSON demandé). Voici son journal des "
          "dernières semaines (heure locale, type, détail) :\n{events}\n\nIdées déjà refusées ou acceptées, à ne pas "
          "reproposer : {known}.\nRepère au plus 3 habitudes NETTES et répétées (au moins 3 fois, à des heures ou "
          "jours similaires) qu'une tâche planifiée pourrait faire à sa place : allumer/éteindre un appareil, "
          "fermer les rideaux, régler le chauffage, un rappel récurrent, un résumé. Pas de suppositions vagues. "
          "Réponds UNIQUEMENT par du JSON : {{\"habitudes\": [{{\"key\": \"identifiant court\", \"observation\": "
          "\"ce que tu as remarqué, en une phrase\", \"proposition\": \"ce que la tâche ferait, en une phrase\", "
          "\"task\": {{\"kind\": \"agent\", \"text\": \"consigne de la tâche (ex. « éteins light.lampe avec l'outil "
          "maison »)\", \"when\": \"AAAA-MM-JJTHH:MM (prochaine occurrence)\", \"repeat\": \"daily|weekdays|weekly\"}}}}]}}. "
          "Rien de net : {{\"habitudes\": []}}.")


class Habits:
    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(DATA_DIR / "events.db")
        self.db.execute("CREATE TABLE IF NOT EXISTS events (at REAL NOT NULL, chat_id INTEGER, type TEXT, detail TEXT)")
        self.db.commit()
        self.state_file = DATA_DIR / "habits.json"

    # ---------- journal ----------

    def log(self, chat_id: int, kind: str, detail: str) -> None:
        self.db.execute("INSERT INTO events VALUES (?, ?, ?, ?)", (time.time(), chat_id, kind, detail[:200]))
        self.db.execute("DELETE FROM events WHERE at < ?", (time.time() - KEEP,))
        self.db.commit()

    def events_text(self, chat_id: int, limit: int = 400) -> str:
        rows = self.db.execute("SELECT at, type, detail FROM events WHERE chat_id = ? ORDER BY at DESC LIMIT ?",
                               (chat_id, limit)).fetchall()
        return "\n".join(f"{datetime.fromtimestamp(a, TZ):%a %d/%m %H:%M} | {t} | {d}" for a, t, d in reversed(rows))

    # ---------- habitudes ----------

    def _state(self) -> dict:
        try:
            st = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            st = {}
        st.setdefault("accepted", {})   # key -> {proposition, task_id}
        st.setdefault("refused", [])
        st.setdefault("pending", {})    # id -> habitude proposée
        return st

    def _save(self, st: dict) -> None:
        self.state_file.write_text(json.dumps(st, ensure_ascii=False))

    def prompt(self, chat_id: int) -> str | None:
        events = self.events_text(chat_id)
        if events.count("\n") < 10:  # trop peu d'historique pour en tirer quoi que ce soit
            return None
        st = self._state()
        return PROMPT.format(events=events, known=", ".join(list(st["accepted"]) + st["refused"]) or "aucune")

    def propose(self, answer: str) -> list[dict]:
        m = re.search(r"\{.*\}", answer or "", re.S)
        try:
            items = json.loads(m.group(0)).get("habitudes", []) if m else []
        except ValueError:
            items = []
        st = self._state()
        out = []
        for h in items[:3]:
            if not isinstance(h, dict) or not h.get("key") or not isinstance(h.get("task"), dict):
                continue
            key = str(h["key"])[:60].lower()
            if key in st["accepted"] or key in st["refused"]:
                continue
            pid = secrets.token_hex(5)
            st["pending"][pid] = {**h, "key": key, "at": time.time()}
            out.append({"id": pid, **h})
        self._save(st)
        return out

    def decide(self, pid: str, accept: bool, tasks, chat_id: int) -> str:
        st = self._state()
        h = st["pending"].pop(pid, None)
        if not h:
            self._save(st)
            return "Proposition expirée."
        if not accept:
            st["refused"].append(h["key"])
            self._save(st)
            return "D'accord, je ne le proposerai plus."
        t = h["task"]
        task = tasks.add(chat_id, t.get("kind", "agent"), t["text"], t["when"], t.get("repeat", "daily"),
                         tag=f"habitude:{h['key']}")
        st["accepted"][h["key"]] = {"proposition": h.get("proposition", ""), "task_id": task["id"]}
        self._save(st)
        return f"C'est en place (tâche #{task['id']}). /oublie pour la retirer."

    def accepted(self) -> dict:
        return self._state()["accepted"]

    def forget(self, key: str, tasks, chat_id: int) -> bool:
        st = self._state()
        if key not in st["accepted"]:
            return False
        st["accepted"].pop(key)
        st["refused"].append(key)  # ne pas la reproposer
        self._save(st)
        tasks.cancel_tag(chat_id, f"habitude:{key}")
        return True
