"""Tâches système de HomeGofer (distinctes des tâches de l'utilisateur, invisibles dans /taches).

Chaque tâche a des heures de passage ; l'état (dernier passage) est gardé dans data/system_jobs.json, pour ne pas
rejouer une tâche après un redémarrage. Elles tournent sur le modèle des tâches de fond (Haiku).
"""
import asyncio
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger("homegofer.jobs")
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
TZ = ZoneInfo(os.environ.get("TZ", "Europe/Paris"))
STATE = DATA_DIR / "system_jobs.json"


def _state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def _save(st: dict) -> None:
    STATE.write_text(json.dumps(st))


async def run_jobs(jobs: list[dict]) -> None:
    """jobs : [{"name", "times": ["07:30", ...], "weekday": 6 (facultatif, 0 = lundi), "run": coroutine sans argument}]"""
    while True:
        now = datetime.now(TZ)
        st = _state()
        for job in jobs:
            if "weekday" in job and now.weekday() != job["weekday"]:
                continue
            times = job["times_fn"](now) if "times_fn" in job else job["times"]  # heures réglables (ex. briefing)
            for hhmm in times:
                h, m = map(int, hhmm.split(":"))
                slot = now.replace(hour=h, minute=m, second=0, microsecond=0)
                key = f"{job['name']}@{slot:%Y-%m-%d %H:%M}"
                # Fenêtre de 2 h : un passage manqué de peu (redémarrage) est rattrapé, pas au-delà.
                if slot <= now and (now - slot).total_seconds() < 7200 and st.get(job["name"] + hhmm) != key:
                    st[job["name"] + hhmm] = key
                    _save(st)
                    try:
                        log.info("tâche système %s", job["name"])
                        await job["run"]()
                    except Exception:
                        log.exception("tâche système %s en échec", job["name"])
        await asyncio.sleep(60)
