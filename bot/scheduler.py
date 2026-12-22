"""Rappels et tâches planifiées de HomeGofer.

Deux sortes de tâches, stockées dans SQLite (/data/tasks.db) et donc gardées après un redémarrage :
- reminder : à l'heure dite, le bot envoie le texte tel quel (« Rappel : appeler le garage »).
- agent    : à l'heure dite, Claude exécute la consigne (résumé du matin, surveiller un prix…) et envoie le résultat.
             S'il n'y a rien à signaler, Claude répond RIEN et aucun message n'est envoyé.

Répétition : none, daily, weekdays (lun-ven), weekly, monthly, ou interval (toutes les N minutes).
L'heure est toujours celle du fuseau de l'utilisateur (TZ) : un rappel « tous les jours à 8h » reste à 8h
après un changement d'heure.
"""
import asyncio
import calendar
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger("homegofer.scheduler")

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
TZ = ZoneInfo(os.environ.get("TZ", "Europe/Paris"))
MAX_ACTIVE = int(os.environ.get("TASKS_MAX_ACTIVE", "30"))
MIN_INTERVAL_REMINDER = 5      # minutes
MIN_INTERVAL_AGENT = 30        # minutes : chaque passage d'une tâche agent coûte un appel à Claude
AGENT_LATE_SKIP = 3 * 3600     # une tâche agent manquée de plus de 3 h (bot arrêté) passe à la suivante
CHECK_EVERY = 20               # secondes
REPEATS = ("none", "daily", "weekdays", "weekly", "monthly", "interval")
NOTHING = "RIEN"


class Tasks:
    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(DATA_DIR / "tasks.db")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            kind TEXT NOT NULL,              -- reminder | agent
            text TEXT NOT NULL,
            first_local TEXT NOT NULL,       -- première échéance, heure locale ISO (sert d'ancre aux répétitions)
            repeat TEXT NOT NULL,
            interval_minutes INTEGER,
            next_run REAL NOT NULL,          -- timestamp Unix
            runs INTEGER NOT NULL DEFAULT 0,
            active INTEGER NOT NULL DEFAULT 1,
            created REAL NOT NULL)""")
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(tasks)")}
        if "until_ts" not in cols:  # fin facultative (ex. tâches d'un voyage) et étiquette de regroupement
            self.db.execute("ALTER TABLE tasks ADD COLUMN until_ts REAL")
        if "tag" not in cols:
            self.db.execute("ALTER TABLE tasks ADD COLUMN tag TEXT")
        self.db.commit()

    # ---------- création / lecture / annulation ----------

    def add(self, chat_id: int, kind: str, text: str, when: str, repeat: str = "none",
            interval_minutes: int | None = None, until: str | None = None, tag: str | None = None) -> dict:
        if kind not in ("reminder", "agent"):
            raise ValueError("kind doit valoir reminder ou agent")
        if repeat not in REPEATS:
            raise ValueError(f"repeat doit valoir l'un de {', '.join(REPEATS)}")
        text = text.strip()
        if not text:
            raise ValueError("texte vide")
        if repeat == "interval":
            minimum = MIN_INTERVAL_AGENT if kind == "agent" else MIN_INTERVAL_REMINDER
            if not interval_minutes or interval_minutes < minimum:
                raise ValueError(f"interval_minutes doit être d'au moins {minimum} pour ce type de tâche")
        if self.count_active(chat_id) >= MAX_ACTIVE:
            raise ValueError(f"trop de tâches actives ({MAX_ACTIVE} max) : annule-en d'abord")
        first = parse_local(when)
        now = datetime.now(TZ)
        if first < now - timedelta(minutes=1):
            if repeat == "none":
                raise ValueError(f"cette date est déjà passée ({first:%d/%m/%Y %H:%M}) ; maintenant : {now:%d/%m/%Y %H:%M}")
            first_run = next_after(first, repeat, interval_minutes, now)
        else:
            first_run = first
        until_ts = parse_local(until).timestamp() if until else None
        cur = self.db.execute(
            "INSERT INTO tasks (chat_id, kind, text, first_local, repeat, interval_minutes, next_run, created, until_ts, tag) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (chat_id, kind, text, first.isoformat(timespec="minutes"), repeat, interval_minutes,
             first_run.timestamp(), time.time(), until_ts, tag))
        self.db.commit()
        return self.get(chat_id, cur.lastrowid)

    def get(self, chat_id: int, task_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM tasks WHERE id = ? AND chat_id = ?", (task_id, chat_id)).fetchone()
        return dict(row) if row else None

    def active(self, chat_id: int) -> list[dict]:
        rows = self.db.execute("SELECT * FROM tasks WHERE chat_id = ? AND active = 1 ORDER BY next_run",
                               (chat_id,)).fetchall()
        return [dict(r) for r in rows]

    def count_active(self, chat_id: int) -> int:
        return self.db.execute("SELECT COUNT(*) FROM tasks WHERE chat_id = ? AND active = 1", (chat_id,)).fetchone()[0]

    def cancel_tag(self, chat_id: int, tag: str) -> int:
        cur = self.db.execute("UPDATE tasks SET active = 0 WHERE chat_id = ? AND tag = ? AND active = 1", (chat_id, tag))
        self.db.commit()
        return cur.rowcount

    def by_tag(self, chat_id: int, tag: str) -> list[dict]:
        rows = self.db.execute("SELECT * FROM tasks WHERE chat_id = ? AND tag = ? AND active = 1 ORDER BY next_run",
                               (chat_id, tag)).fetchall()
        return [dict(r) for r in rows]

    def cancel(self, chat_id: int, task_id: int) -> bool:
        cur = self.db.execute("UPDATE tasks SET active = 0 WHERE id = ? AND chat_id = ? AND active = 1",
                              (task_id, chat_id))
        self.db.commit()
        return cur.rowcount > 0

    # ---------- exécution ----------

    def due(self) -> list[dict]:
        rows = self.db.execute("SELECT * FROM tasks WHERE active = 1 AND next_run <= ? ORDER BY next_run",
                               (time.time(),)).fetchall()
        return [dict(r) for r in rows]

    def advance(self, task: dict) -> None:
        """Après un passage (ou un passage sauté) : calcule la prochaine échéance, ou désactive la tâche."""
        if task["repeat"] == "none":
            self.db.execute("UPDATE tasks SET active = 0, runs = runs + 1 WHERE id = ?", (task["id"],))
        else:
            anchor = parse_local(task["first_local"])
            nxt = next_after(anchor, task["repeat"], task["interval_minutes"], datetime.now(TZ))
            if task.get("until_ts") and nxt.timestamp() > task["until_ts"]:  # fin atteinte
                self.db.execute("UPDATE tasks SET active = 0, runs = runs + 1 WHERE id = ?", (task["id"],))
            else:
                self.db.execute("UPDATE tasks SET next_run = ?, runs = runs + 1 WHERE id = ?",
                                (nxt.timestamp(), task["id"]))
        self.db.commit()


# ---------- dates ----------

def parse_local(when: str) -> datetime:
    """« 2026-12-15T09:00 » (heure locale) -> datetime avec fuseau. Un fuseau explicite est converti."""
    try:
        dt = datetime.fromisoformat(when.strip())
    except ValueError:
        raise ValueError("date invalide : utiliser le format AAAA-MM-JJTHH:MM (heure locale)") from None
    return dt.replace(tzinfo=TZ) if dt.tzinfo is None else dt.astimezone(TZ)


def _add_months(dt: datetime, months: int) -> datetime:
    month = dt.month - 1 + months
    year, month = dt.year + month // 12, month % 12 + 1
    day = min(dt.day, calendar.monthrange(year, month)[1])  # le 31 devient le 30 ou le 28 si besoin
    return dt.replace(year=year, month=month, day=day)


def next_after(anchor: datetime, repeat: str, interval_minutes: int | None, now: datetime) -> datetime:
    """Première occurrence strictement après now, en gardant l'heure murale de l'ancre."""
    if repeat == "interval":  # calcul en temps réel (UTC) : un vrai intervalle, même au changement d'heure
        if anchor > now:
            return anchor
        step = interval_minutes * 60
        n = int((now.timestamp() - anchor.timestamp()) // step) + 1
        return datetime.fromtimestamp(anchor.timestamp() + n * step, TZ)
    if repeat == "monthly":
        k = 0
        while True:
            cand = _add_months(anchor, k)
            if cand > now:
                return cand
            k += 1
    # daily / weekdays / weekly : on avance jour par jour à partir de la date de l'ancre (heure murale fixe)
    days = 7 if repeat == "weekly" else 1
    cand = anchor
    if cand <= now:
        skip = max(0, (now.date() - anchor.date()).days // days - 1)
        cand = datetime.combine(anchor.date() + timedelta(days=skip * days), anchor.timetz())
    while cand <= now or (repeat == "weekdays" and cand.weekday() >= 5):
        cand = datetime.combine(cand.date() + timedelta(days=days), anchor.timetz())
    return cand


REPEAT_LABELS = {"none": "une fois", "daily": "tous les jours", "weekdays": "du lundi au vendredi",
                 "weekly": "chaque semaine", "monthly": "chaque mois"}


def describe(task: dict) -> str:
    nxt = datetime.fromtimestamp(task["next_run"], TZ)
    if task["repeat"] == "interval":
        rep = f"toutes les {task['interval_minutes']} min"
    else:
        rep = REPEAT_LABELS[task["repeat"]]
    icon = "⏰" if task["kind"] == "reminder" else "🤖"
    day = ("lun", "mar", "mer", "jeu", "ven", "sam", "dim")[nxt.weekday()]
    return f"{icon} #{task['id']} · {day} {nxt:%d/%m %H:%M} · {rep} · {task['text']}"


# ---------- boucle ----------

async def run_forever(tasks: Tasks, send, run_agent) -> None:
    """send(chat_id, text) envoie un message ; run_agent(chat_id, task) renvoie le texte produit par Claude."""
    log.info("planificateur démarré (%d tâche(s) active(s))",
             tasks.db.execute("SELECT COUNT(*) FROM tasks WHERE active = 1").fetchone()[0])
    while True:
        try:
            for task in tasks.due():
                late = time.time() - task["next_run"]
                try:
                    if task["kind"] == "reminder":
                        prefix = "⏰ Rappel" + (" (en retard)" if late > 300 else "")
                        await send(task["chat_id"], f"{prefix} : {task['text']}")
                    elif late > AGENT_LATE_SKIP:
                        log.info("tâche #%s manquée depuis %.0f min : passage sauté", task["id"], late / 60)
                    else:
                        log.info("tâche agent #%s", task["id"])
                        answer = (await run_agent(task["chat_id"], task)).strip()
                        if answer and answer.upper().strip(" .!") != NOTHING:
                            await send(task["chat_id"], f"🤖 {answer}")
                except Exception:
                    log.exception("échec de la tâche #%s", task["id"])
                finally:
                    tasks.advance(task)  # même en cas d'échec : pas de boucle infinie sur une tâche cassée
        except Exception:
            log.exception("erreur du planificateur")
        await asyncio.sleep(CHECK_EVERY)
