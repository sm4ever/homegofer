"""Mémoire de HomeGofer.

- Historique : chaque conversation est enregistrée dans SQLite et survit aux redémarrages.
  Après SESSION_IDLE_HOURS sans message, une nouvelle conversation commence.
- Souvenirs long terme : faits courts stockés dans Qdrant, vectorisés par Ollama (bge-m3).
"""
import json
import logging
import os
import sqlite3
import time
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import aiohttp
from qdrant_client import AsyncQdrantClient, models

log = logging.getLogger("homegofer.memory")

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
TZ = ZoneInfo(os.environ.get("TZ", "Europe/Paris"))
SESSION_IDLE_HOURS = float(os.environ.get("SESSION_IDLE_HOURS", "6"))
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
EMBED_MODEL = os.environ.get("EMBED_MODEL", "bge-m3")
QDRANT_URL = os.environ.get("QDRANT_URL", "http://qdrant:6333")
COLLECTION = "souvenirs"
MIN_SCORE = float(os.environ.get("MEMORY_MIN_SCORE", "0.45"))


# ---------- Historique des conversations (SQLite) ----------

class History:
    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(DATA_DIR / "history.db")
        self.db.execute("""CREATE TABLE IF NOT EXISTS conversations (
            chat_id INTEGER PRIMARY KEY, messages TEXT NOT NULL, updated REAL NOT NULL)""")
        self.db.commit()

    def load(self, chat_id: int) -> list:
        row = self.db.execute("SELECT messages, updated FROM conversations WHERE chat_id = ?", (chat_id,)).fetchone()
        if not row or time.time() - row[1] > SESSION_IDLE_HOURS * 3600:
            return []
        return json.loads(row[0])

    def save(self, chat_id: int, messages: list) -> None:
        self.db.execute("INSERT OR REPLACE INTO conversations VALUES (?, ?, ?)",
                        (chat_id, json.dumps(messages, ensure_ascii=False), time.time()))
        self.db.commit()

    def clear(self, chat_id: int) -> None:
        self.db.execute("DELETE FROM conversations WHERE chat_id = ?", (chat_id,))
        self.db.commit()


def to_jsonable(content) -> list:
    """Convertit les blocs du SDK (réponse de Claude) en dicts JSON, tels quels, pour les renvoyer plus tard."""
    out = []
    for block in content:
        out.append(block if isinstance(block, dict) else block.model_dump(mode="json", exclude_none=True))
    return out


# ---------- Souvenirs long terme (Qdrant + Ollama) ----------

class Memories:
    def __init__(self) -> None:
        self.qdrant = AsyncQdrantClient(url=QDRANT_URL)
        self.ready = False

    async def embed(self, text: str) -> list[float]:
        timeout = aiohttp.ClientTimeout(total=60)
        async with aiohttp.ClientSession(timeout=timeout) as http:
            async with http.post(f"{OLLAMA_URL}/api/embed", json={"model": EMBED_MODEL, "input": text}) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Ollama {resp.status} : {(await resp.text())[:200]}")
                return (await resp.json())["embeddings"][0]

    async def _ensure(self, size: int) -> None:
        if self.ready:
            return
        if not await self.qdrant.collection_exists(COLLECTION):
            await self.qdrant.create_collection(
                COLLECTION, vectors_config=models.VectorParams(size=size, distance=models.Distance.COSINE))
            await self.qdrant.create_payload_index(COLLECTION, "chat_id", models.PayloadSchemaType.INTEGER)
        self.ready = True

    def _filter(self, chat_id: int) -> models.Filter:
        return models.Filter(must=[models.FieldCondition(key="chat_id", match=models.MatchValue(value=chat_id))])

    async def remember(self, chat_id: int, fact: str) -> str:
        vector = await self.embed(fact)
        await self._ensure(len(vector))
        # Évite les doublons : si un souvenir quasi identique existe, on le remplace.
        near = await self.qdrant.query_points(COLLECTION, query=vector, query_filter=self._filter(chat_id), limit=1)
        point_id = near.points[0].id if near.points and near.points[0].score > 0.92 else str(uuid.uuid4())
        await self.qdrant.upsert(COLLECTION, points=[models.PointStruct(id=point_id, vector=vector, payload={
            "chat_id": chat_id, "fact": fact, "at": datetime.now(TZ).isoformat(timespec="minutes")})])
        return point_id

    async def recall(self, chat_id: int, query: str, limit: int = 5) -> list[dict]:
        vector = await self.embed(query)
        await self._ensure(len(vector))
        res = await self.qdrant.query_points(COLLECTION, query=vector, query_filter=self._filter(chat_id),
                                             limit=limit, score_threshold=MIN_SCORE)
        return [{"id": str(p.id), "score": round(p.score, 2), **p.payload} for p in res.points]

    async def forget(self, chat_id: int, point_id: str) -> None:
        await self.qdrant.delete(COLLECTION, points_selector=models.FilterSelector(filter=models.Filter(must=[
            models.HasIdCondition(has_id=[point_id]),
            models.FieldCondition(key="chat_id", match=models.MatchValue(value=chat_id))])))

    async def all(self, chat_id: int) -> list[dict]:
        if not await self.qdrant.collection_exists(COLLECTION):
            return []
        points, _ = await self.qdrant.scroll(COLLECTION, scroll_filter=self._filter(chat_id), limit=200)
        return [{"id": str(p.id), **p.payload} for p in points]
