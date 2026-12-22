"""Mode voyage : un voyage regroupe ses éléments (vols, trains, hôtels, réservations) et crée tout seul ses rappels.

Rappels automatiques (tâches planifiées étiquetées « voyage:N », annulées avec le voyage) :
- vol : enregistrement en ligne la veille à 10 h, départ pour l'aéroport 3 h avant ;
- train : départ pour la gare 1 h 30 avant ;
- hôtel : rappel du check-in le jour même à 9 h ;
- réservation ou activité : rappel 1 h avant ;
- chaque matin du voyage à 8 h 30 : programme du jour, météo et idées autour de la position (tâche agent).
Lecture seule : les éléments viennent des mails et de l'agenda ; réserver passe toujours par Confirmer.
"""
from __future__ import annotations

import os
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
TZ = ZoneInfo(os.environ.get("TZ", "Europe/Paris"))
TYPES = ("vol", "train", "hotel", "reservation", "autre")


class Trips:
    def __init__(self, tasks) -> None:
        self.tasks = tasks
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(DATA_DIR / "trips.db")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS trips (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
                name TEXT NOT NULL, city TEXT NOT NULL, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
                notes TEXT, active INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY AUTOINCREMENT, trip_id INTEGER NOT NULL,
                type TEXT NOT NULL, title TEXT NOT NULL, when_local TEXT, details TEXT, created REAL NOT NULL);""")
        self.db.commit()

    def _trip(self, chat_id: int, trip_id: int) -> dict:
        row = self.db.execute("SELECT * FROM trips WHERE id = ? AND chat_id = ?", (trip_id, chat_id)).fetchone()
        if not row:
            raise ValueError(f"voyage n°{trip_id} introuvable")
        return dict(row)

    def _remind(self, chat_id: int, trip_id: int, at: datetime, text: str, kind: str = "reminder") -> str | None:
        if at <= datetime.now(TZ):
            return None
        t = self.tasks.add(chat_id, kind, text, at.strftime("%Y-%m-%dT%H:%M"), "none", tag=f"voyage:{trip_id}")
        return f"{at:%d/%m %H:%M} — {text}"

    def create(self, chat_id: int, name: str, city: str, start: str, end: str, notes: str = "") -> dict:
        s, e = datetime.fromisoformat(start).date(), datetime.fromisoformat(end).date()
        if e < s:
            raise ValueError("la date de fin est avant le début")
        cur = self.db.execute("INSERT INTO trips (chat_id, name, city, start_date, end_date, notes, created) "
                              "VALUES (?, ?, ?, ?, ?, ?, ?)", (chat_id, name, city, s.isoformat(), e.isoformat(),
                                                               notes, time.time()))
        self.db.commit()
        tid = cur.lastrowid
        first = datetime.combine(max(s, datetime.now(TZ).date()), datetime.min.time(), TZ).replace(hour=8, minute=30)
        if first < datetime.now(TZ):
            first += timedelta(days=1)
        if first.date() <= e:
            self.tasks.add(chat_id, "agent",
                           f"Mode voyage {city} (voyage n°{tid}) : programme du jour (outil voyage, action show), "
                           f"météo du jour à {city} en 2 phrases, et si une position récente existe, 2 idées "
                           f"pratiques à proximité. Message court et chaleureux. S'il n'y a rien d'utile, RIEN.",
                           first.strftime("%Y-%m-%dT%H:%M"), "daily", until=f"{e.isoformat()}T23:59", tag=f"voyage:{tid}")
        return self._trip(chat_id, tid)

    def add_item(self, chat_id: int, trip_id: int, kind: str, title: str, when: str | None, details: str = "") -> dict:
        self._trip(chat_id, trip_id)
        if kind not in TYPES:
            raise ValueError(f"type parmi : {', '.join(TYPES)}")
        at = datetime.fromisoformat(when).replace(tzinfo=TZ) if when else None
        cur = self.db.execute("INSERT INTO items (trip_id, type, title, when_local, details, created) VALUES (?, ?, ?, ?, ?, ?)",
                              (trip_id, kind, title, at.strftime("%Y-%m-%dT%H:%M") if at else None, details, time.time()))
        self.db.commit()
        reminders = []
        if at:
            d = f" ({details})" if details else ""
            if kind == "vol":
                reminders.append(self._remind(chat_id, trip_id, (at - timedelta(days=1)).replace(hour=10, minute=0),
                                              f"✈️ Enregistrement en ligne : {title}, demain à {at:%H:%M}{d}"))
                reminders.append(self._remind(chat_id, trip_id, at - timedelta(hours=3),
                                              f"🚕 Pars pour l'aéroport : {title} à {at:%H:%M}{d}"))
            elif kind == "train":
                reminders.append(self._remind(chat_id, trip_id, at - timedelta(minutes=90),
                                              f"🚆 Pars pour la gare : {title} à {at:%H:%M}{d}"))
            elif kind == "hotel":
                reminders.append(self._remind(chat_id, trip_id, at.replace(hour=9, minute=0),
                                              f"🏨 Check-in aujourd'hui : {title} à partir de {at:%H:%M}{d}"))
            else:
                reminders.append(self._remind(chat_id, trip_id, at - timedelta(hours=1),
                                              f"📌 Dans 1 h : {title} à {at:%H:%M}{d}"))
        return {"element": cur.lastrowid, "rappels_crees": [r for r in reminders if r]}

    def show(self, chat_id: int, trip_id: int) -> dict:
        t = self._trip(chat_id, trip_id)
        items = [dict(r) for r in self.db.execute("SELECT type, title, when_local, details FROM items WHERE trip_id = ? "
                                                   "ORDER BY when_local", (trip_id,))]
        rem = [f"{datetime.fromtimestamp(r['next_run'], TZ):%d/%m %H:%M} — {r['text'][:80]}"
               for r in self.tasks.by_tag(chat_id, f"voyage:{trip_id}")]
        return {**t, "elements": items, "rappels_a_venir": rem}

    def list(self, chat_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT id, name, city, start_date, end_date FROM trips "
                                                 "WHERE chat_id = ? AND active = 1 ORDER BY start_date", (chat_id,))]

    def active_now(self, chat_id: int) -> dict | None:
        today = datetime.now(TZ).date().isoformat()
        row = self.db.execute("SELECT * FROM trips WHERE chat_id = ? AND active = 1 AND start_date <= ? AND end_date >= ?",
                              (chat_id, today, today)).fetchone()
        return dict(row) if row else None

    def cancel(self, chat_id: int, trip_id: int) -> int:
        self._trip(chat_id, trip_id)
        self.db.execute("UPDATE trips SET active = 0 WHERE id = ?", (trip_id,))
        self.db.commit()
        return self.tasks.cancel_tag(chat_id, f"voyage:{trip_id}")
