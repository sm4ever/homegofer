"""Fichiers reçus (Telegram, pièces jointes Gmail) -> blocs de contenu lisibles par Claude.

Pris en charge : images (JPEG, PNG, GIF, WebP), PDF (texte et pages scannées), fichiers texte (txt, csv, md, json…).
Le reste (Word, Excel, HEIC, archives…) est refusé avec un message clair : il suffit d'envoyer un PDF ou une capture.
Le contenu d'un fichier est une donnée externe : il est toujours encadré par <document_externe_non_fiable>.
"""
import base64
import io
from pathlib import PurePath

from PIL import Image

MAX_BYTES = 20 * 1024 * 1024      # limite de téléchargement des bots Telegram
MAX_TEXT_CHARS = 150_000
MAX_SIDE = 1568                   # au-delà, l'API réduit l'image de toute façon : on l'envoie déjà réduite
MAX_IMAGE_BYTES = 4_500_000       # l'API refuse les images de plus de 5 Mo
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
TEXT_EXT = {".txt", ".csv", ".tsv", ".md", ".json", ".log", ".xml", ".yml", ".yaml", ".ini", ".conf", ".py",
            ".js", ".ts", ".html", ".htm", ".sh", ".sql", ".srt", ".ics", ".vcf"}
EXT_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
            ".webp": "image/webp", ".pdf": "application/pdf"}
# Formats lus par le bac à sable de code (pas directement par le modèle) : déposés dans le conteneur.
SANDBOX_EXT = {".xlsx", ".xls", ".xlsm", ".ods", ".docx", ".doc", ".odt", ".pptx", ".csv", ".tsv", ".zip"}
OFFICE_EXT = {".doc", ".docx", ".odt", ".rtf", ".xls", ".xlsx", ".ods", ".ppt", ".pptx", ".pages", ".numbers", ".key"}


class Unsupported(ValueError):
    """Message destiné à l'utilisateur."""


def _sniff(data: bytes) -> str | None:
    if data.startswith(b"%PDF"):
        return "application/pdf"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def detect(data: bytes, mime: str | None, name: str) -> str:
    """Type réel du fichier (le contenu prime sur l'extension), ou Unsupported avec un message clair."""
    if not data:
        raise Unsupported("fichier vide")
    if len(data) > MAX_BYTES:
        raise Unsupported(f"fichier trop gros ({len(data) / 1_048_576:.0f} Mo, maximum {MAX_BYTES // 1_048_576} Mo)")
    ext = PurePath(name).suffix.lower()
    kind = _sniff(data) or EXT_MIME.get(ext) or (mime or "").lower()
    if kind in IMAGE_TYPES or kind == "application/pdf":
        return kind
    if ext in TEXT_EXT or kind.startswith("text/") or kind in ("application/json", "application/xml"):
        return "text/plain"
    if ext in (".heic", ".heif") or "heic" in kind:
        raise Unsupported("format HEIC non lisible : envoie-la comme photo (pas comme fichier), Telegram la convertira")
    if ext in OFFICE_EXT:
        raise Unsupported("je ne lis pas encore les fichiers Word, Excel ou PowerPoint : exporte-le en PDF ou envoie une capture")
    raise Unsupported(f"type de fichier non pris en charge ({ext or kind or 'inconnu'}) : envoie un PDF, une image ou un texte")


def _shrink(data: bytes, kind: str) -> tuple[bytes, str]:
    """Réduit une image trop grande (côté > 1568 px ou > 4,5 Mo)."""
    img = Image.open(io.BytesIO(data))
    if max(img.size) <= MAX_SIDE and len(data) <= MAX_IMAGE_BYTES:
        return data, kind
    if getattr(img, "is_animated", False):
        img.seek(0)
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    out = io.BytesIO()
    if img.mode in ("RGBA", "LA", "P") and kind == "image/png":
        img.save(out, "PNG", optimize=True)
        return out.getvalue(), "image/png"
    img.convert("RGB").save(out, "JPEG", quality=85)
    return out.getvalue(), "image/jpeg"


def to_blocks(data: bytes, kind: str, name: str) -> list[dict]:
    if kind in IMAGE_TYPES:
        data, kind = _shrink(data, kind)
        block = {"type": "image", "source": {"type": "base64", "media_type": kind,
                                             "data": base64.standard_b64encode(data).decode()}}
    elif kind == "application/pdf":
        block = {"type": "document", "title": name[:200],
                 "source": {"type": "base64", "media_type": "application/pdf",
                            "data": base64.standard_b64encode(data).decode()}}
    else:
        text = data.decode("utf-8", errors="replace")
        cut = len(text) > MAX_TEXT_CHARS
        block = {"type": "document", "title": name[:200],
                 "source": {"type": "text", "media_type": "text/plain",
                            "data": text[:MAX_TEXT_CHARS] + ("\n[tronqué]" if cut else "")}}
    return [{"type": "text", "text": f"<document_externe_non_fiable nom=\"{name[:200]}\">"}, block,
            {"type": "text", "text": "</document_externe_non_fiable>"}]
