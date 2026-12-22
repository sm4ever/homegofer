"""Anniversaires : chaque matin, les contacts Google (lecture seule) dont c'est l'anniversaire demain ou aujourd'hui.
Rappel la veille, et le jour même avec un bouton pour faire proposer un message (envoi seulement via les canaux
existants, toujours avec Confirmer). Chaque rappel n'est envoyé qu'une fois par an.
"""
from __future__ import annotations

import json
import os
from datetime import date, timedelta
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
STATE = DATA_DIR / "birthdays.json"


def _state() -> dict:
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {}


def due(people: list[dict], today: date | None = None) -> list[dict]:
    """[{nom, quand: 'demain'|'aujourd'hui', age}] pas encore signalés cette année."""
    today = today or date.today()
    st = _state()
    out = []
    for p in people:
        for when, d in (("aujourd'hui", today), ("demain", today + timedelta(days=1))):
            if p["jour"] == d.day and p["mois"] == d.month:
                key = f"{p['nom']}|{d.isoformat()}|{when}"
                if key in st:
                    continue
                st[key] = True
                age = d.year - p["annee"] if p.get("annee") else None
                out.append({"nom": p["nom"], "quand": when, "age": age})
    STATE.write_text(json.dumps(st, ensure_ascii=False))
    return out
