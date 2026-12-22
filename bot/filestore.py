"""Fichiers reçus (Telegram ou pièces jointes Gmail), gardés 30 jours dans /data/files pour les questions de suite."""
import os
import re
import sqlite3
import time
from pathlib import Path

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
FILES_DIR = DATA_DIR / "files"
KEEP_DAYS = int(os.environ.get("FILES_KEEP_DAYS", "30"))


class FileStore:
    def __init__(self) -> None:
        FILES_DIR.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(DATA_DIR / "files.db")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE IF NOT EXISTS files (
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, name TEXT NOT NULL,
            kind TEXT NOT NULL, size INTEGER NOT NULL, pages INTEGER, source TEXT NOT NULL,
            path TEXT NOT NULL, created REAL NOT NULL)""")
        self.db.commit()

    def add(self, chat_id: int, data: bytes, name: str, kind: str, source: str) -> dict:
        self.purge()
        pages = count_pdf_pages(data) if kind == "application/pdf" else None
        cur = self.db.execute("INSERT INTO files (chat_id, name, kind, size, pages, source, path, created) "
                              "VALUES (?, ?, ?, ?, ?, ?, '', ?)",
                              (chat_id, name, kind, len(data), pages, source, time.time()))
        file_id = cur.lastrowid
        safe = re.sub(r"[^\w.-]", "_", name)[-80:] or "fichier"
        path = FILES_DIR / f"{file_id}_{safe}"
        path.write_bytes(data)
        os.chmod(path, 0o600)
        self.db.execute("UPDATE files SET path = ? WHERE id = ?", (str(path), file_id))
        self.db.commit()
        return self.get(chat_id, file_id)

    def get(self, chat_id: int, file_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM files WHERE id = ? AND chat_id = ?", (file_id, chat_id)).fetchone()
        return dict(row) if row else None

    def read(self, info: dict) -> bytes:
        return Path(info["path"]).read_bytes()

    def recent(self, chat_id: int, limit: int = 30) -> list[dict]:
        rows = self.db.execute("SELECT * FROM files WHERE chat_id = ? ORDER BY id DESC LIMIT ?", (chat_id, limit))
        return [dict(r) for r in rows]

    def purge(self) -> int:
        limit = time.time() - KEEP_DAYS * 86400
        old = self.db.execute("SELECT id, path FROM files WHERE created < ?", (limit,)).fetchall()
        for row in old:
            Path(row["path"]).unlink(missing_ok=True)
        self.db.execute("DELETE FROM files WHERE created < ?", (limit,))
        self.db.commit()
        return len(old)


def count_pdf_pages(data: bytes) -> int | None:
    n = len(re.findall(rb"/Type\s*/Page[^s]", data))
    return n or None


def describe(info: dict) -> str:
    size = f"{info['size'] / 1_048_576:.1f} Mo" if info["size"] >= 1_048_576 else f"{max(1, info['size'] // 1024)} Ko"
    pages = f", {info['pages']} p." if info.get("pages") else ""
    kind = {"application/pdf": "PDF"}.get(info["kind"], info["kind"].split("/")[-1])
    src = " (pièce jointe Gmail)" if info["source"] == "gmail" else ""
    return f"fichier n°{info['id']} : {info['name']}, {kind}, {size}{pages}{src}"
