"""Coffre de documents : classement permanent des documents importants de l'utilisateur, sur le serveur.

- Fichiers dans data/vault/<catégorie>/<année>/<n°>_<nom> (droits 600), index dans data/vault.db.
- Recherche sémantique : résumé + métadonnées vectorisés par Ollama (bge-m3) dans Qdrant, collection
  « coffre ». Rien ne quitte le réseau local, sauf la lecture du contenu par Claude au moment du classement.
- Inclus dans la sauvegarde quotidienne (data/).
"""
from __future__ import annotations

import os
import re
import shutil
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path

from qdrant_client import models

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
VAULT = DATA_DIR / "vault"
COLLECTION = "coffre"
CATEGORIES = ("factures", "contrats", "impots", "sante", "identite", "banque", "logement", "travail", "vehicule",
              "garanties", "assurances", "voyages", "autres")


class Vault:
    def __init__(self, memories) -> None:
        self.memories = memories  # réutilise l'accès Ollama + Qdrant de la mémoire
        VAULT.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(DATA_DIR / "vault.db")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE IF NOT EXISTS docs (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
            name TEXT NOT NULL, path TEXT NOT NULL, kind TEXT, size INTEGER, category TEXT NOT NULL, title TEXT NOT NULL,
            doc_date TEXT, issuer TEXT, amount TEXT, tags TEXT, summary TEXT, source TEXT, added REAL NOT NULL)""")
        self.db.commit()
        self.ready = False

    async def _ensure(self, size: int) -> None:
        if self.ready:
            return
        q = self.memories.qdrant
        if not await q.collection_exists(COLLECTION):
            await q.create_collection(COLLECTION, vectors_config=models.VectorParams(size=size, distance=models.Distance.COSINE))
            await q.create_payload_index(COLLECTION, "chat_id", models.PayloadSchemaType.INTEGER)
        self.ready = True

    async def add(self, chat_id: int, src_path: str, name: str, kind: str, category: str, title: str,
                  doc_date: str = "", issuer: str = "", amount: str = "", tags: str = "", summary: str = "",
                  source: str = "") -> dict:
        category = category if category in CATEGORIES else "autres"
        dup = self.db.execute("SELECT id FROM docs WHERE chat_id = ? AND name = ? AND size = ?",
                              (chat_id, name, os.path.getsize(src_path))).fetchone()
        if dup:
            return self.get(chat_id, dup["id"]) | {"deja_present": True}
        year = (doc_date or datetime.now().strftime("%Y"))[:4]
        cur = self.db.execute("INSERT INTO docs (chat_id, name, path, kind, size, category, title, doc_date, issuer, "
                              "amount, tags, summary, source, added) VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                              (chat_id, name, kind, os.path.getsize(src_path), category, title, doc_date, issuer,
                               amount, tags, summary, source, time.time()))
        doc_id = cur.lastrowid
        folder = VAULT / category / year
        folder.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^\w.-]", "_", name)[-80:]
        dest = folder / f"{doc_id}_{safe}"
        shutil.copyfile(src_path, dest)
        os.chmod(dest, 0o600)
        self.db.execute("UPDATE docs SET path = ? WHERE id = ?", (str(dest), doc_id))
        self.db.commit()
        text = f"{title}. {category}. {issuer}. {doc_date}. {amount}. {tags}. {summary}"
        try:
            vec = await self.memories.embed(text)
            await self._ensure(len(vec))
            await self.memories.qdrant.upsert(COLLECTION, points=[models.PointStruct(
                id=str(uuid.uuid4()), vector=vec, payload={"chat_id": chat_id, "doc_id": doc_id})])
        except Exception:
            pass  # la recherche par mots-clés reste possible si Ollama est indisponible
        return self.get(chat_id, doc_id)

    def get(self, chat_id: int, doc_id: int) -> dict | None:
        r = self.db.execute("SELECT * FROM docs WHERE id = ? AND chat_id = ?", (doc_id, chat_id)).fetchone()
        return dict(r) if r else None

    def list(self, chat_id: int, category: str | None = None, limit: int = 30) -> list[dict]:
        q, a = "SELECT * FROM docs WHERE chat_id = ?", [chat_id]
        if category:
            q += " AND category = ?"
            a.append(category)
        return [dict(r) for r in self.db.execute(q + " ORDER BY COALESCE(doc_date, '') DESC, id DESC LIMIT ?", (*a, limit))]

    def counts(self, chat_id: int) -> dict:
        return {r[0]: r[1] for r in self.db.execute("SELECT category, COUNT(*) FROM docs WHERE chat_id = ? "
                                                     "GROUP BY category ORDER BY 2 DESC", (chat_id,))}

    async def search(self, chat_id: int, query: str, limit: int = 8) -> list[dict]:
        found: dict[int, dict] = {}
        try:
            vec = await self.memories.embed(query)
            await self._ensure(len(vec))
            res = await self.memories.qdrant.query_points(
                COLLECTION, query=vec, limit=limit, query_filter=models.Filter(must=[
                    models.FieldCondition(key="chat_id", match=models.MatchValue(value=chat_id))]))
            for p in res.points:
                if p.score > 0.35 and (d := self.get(chat_id, p.payload["doc_id"])):
                    found[d["id"]] = d
        except Exception:
            pass
        like = f"%{query}%"
        for r in self.db.execute("SELECT * FROM docs WHERE chat_id = ? AND (title LIKE ? OR issuer LIKE ? OR tags LIKE ? "
                                 "OR summary LIKE ? OR name LIKE ?) LIMIT ?", (chat_id, like, like, like, like, like, limit)):
            found.setdefault(r["id"], dict(r))
        return list(found.values())[:limit]

    def remove(self, chat_id: int, doc_id: int) -> bool:
        d = self.get(chat_id, doc_id)
        if not d:
            return False
        Path(d["path"]).unlink(missing_ok=True)
        self.db.execute("DELETE FROM docs WHERE id = ?", (doc_id,))
        self.db.commit()
        return True


def fmt(d: dict) -> str:
    bits = [d.get("issuer") or "", d.get("doc_date") or "", d.get("amount") or ""]
    extra = " · ".join(b for b in bits if b)
    return f"🗂️ #{d['id']} [{d['category']}] {d['title']}" + (f" — {extra}" if extra else "")
