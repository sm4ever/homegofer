"""Missions longues : un objectif suivi sur plusieurs passages (« trouve un plombier dispo cette semaine »).

Chaque mission a un état (data/missions.db), un carnet de notes, un intervalle entre deux passages et deux
plafonds : nombre de passages et coût en dollars. Elle cherche, compare et prépare, mais n'envoie ni ne réserve
jamais rien elle-même : elle tourne comme une tâche planifiée (pas de Confirmer possible), et l'utilisateur décide
à partir de ses comptes rendus. /missions et /stop <n°>.
"""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DEFAULT_MAX_RUNS = 6
DEFAULT_MAX_COST = 1.00  # dollars
MIN_INTERVAL_H = 1


class Missions:
    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(DATA_DIR / "missions.db")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE IF NOT EXISTS missions (id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL, goal TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active', notes TEXT DEFAULT '',
            result TEXT, interval_h REAL NOT NULL, next_run REAL NOT NULL, runs INTEGER NOT NULL DEFAULT 0,
            max_runs INTEGER NOT NULL, cost REAL NOT NULL DEFAULT 0, max_cost REAL NOT NULL, created REAL NOT NULL)""")
        self.db.commit()

    def create(self, chat_id: int, goal: str, interval_h: float = 6, max_runs: int = DEFAULT_MAX_RUNS,
               max_cost: float = DEFAULT_MAX_COST) -> dict:
        if len([m for m in self.list(chat_id) if m["status"] == "active"]) >= 5:
            raise ValueError("déjà 5 missions actives : termine ou arrête-en une (/stop)")
        interval_h = max(MIN_INTERVAL_H, float(interval_h))
        max_runs = max(1, min(int(max_runs), 20))
        max_cost = max(0.1, min(float(max_cost), 5.0))
        cur = self.db.execute("INSERT INTO missions (chat_id, goal, interval_h, next_run, max_runs, max_cost, created) "
                              "VALUES (?, ?, ?, ?, ?, ?, ?)", (chat_id, goal.strip(), interval_h, time.time(),
                                                               max_runs, max_cost, time.time()))
        self.db.commit()
        return self.get(chat_id, cur.lastrowid)

    def get(self, chat_id: int, mid: int) -> dict | None:
        row = self.db.execute("SELECT * FROM missions WHERE id = ? AND chat_id = ?", (mid, chat_id)).fetchone()
        return dict(row) if row else None

    def list(self, chat_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM missions WHERE chat_id = ? ORDER BY id DESC LIMIT 20",
                                                 (chat_id,))]

    def due(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM missions WHERE status = 'active' AND next_run <= ?",
                                                 (time.time(),))]

    def update(self, chat_id: int, mid: int, note: str = "", status: str | None = None, result: str | None = None,
               next_in_hours: float | None = None) -> dict:
        m = self.get(chat_id, mid)
        if not m:
            raise ValueError(f"mission n°{mid} introuvable")
        notes = (m["notes"] or "") + (f"\n- {time.strftime('%d/%m %H:%M')} {note.strip()}" if note.strip() else "")
        fields = {"notes": notes[-6000:]}
        if status in ("done", "failed"):
            fields["status"] = status
            fields["result"] = (result or "")[:2000]
        if next_in_hours is not None and m["status"] == "active":
            fields["next_run"] = time.time() + max(MIN_INTERVAL_H, float(next_in_hours)) * 3600
        self.db.execute(f"UPDATE missions SET {', '.join(k + ' = ?' for k in fields)} WHERE id = ?",
                        (*fields.values(), mid))
        self.db.commit()
        return self.get(chat_id, mid)

    def after_run(self, mid: int, cost: float) -> dict:
        """Après un passage : compte, coût, prochain passage, et arrêt si un plafond est atteint."""
        m = dict(self.db.execute("SELECT * FROM missions WHERE id = ?", (mid,)).fetchone())
        runs, total = m["runs"] + 1, m["cost"] + cost
        status = m["status"]
        next_run = m["next_run"] if m["next_run"] > time.time() else time.time() + m["interval_h"] * 3600
        if status == "active" and (runs >= m["max_runs"] or total >= m["max_cost"]):
            status = "budget"
        self.db.execute("UPDATE missions SET runs = ?, cost = ?, status = ?, next_run = ? WHERE id = ?",
                        (runs, total, status, next_run, mid))
        self.db.commit()
        return self.get(m["chat_id"], mid)

    def stop(self, chat_id: int, mid: int) -> bool:
        cur = self.db.execute("UPDATE missions SET status = 'stopped' WHERE id = ? AND chat_id = ? AND status = 'active'",
                              (mid, chat_id))
        self.db.commit()
        return cur.rowcount > 0


STATUS = {"active": "▶️ en cours", "done": "✅ terminée", "failed": "❌ échouée", "stopped": "⏹️ arrêtée",
          "budget": "💸 plafond atteint"}


def fmt(m: dict) -> str:
    return (f"🎯 #{m['id']} {m['goal'][:120]} — {STATUS.get(m['status'], m['status'])} "
            f"({m['runs']}/{m['max_runs']} passages, {m['cost']:.2f}/{m['max_cost']:.2f} $)")
