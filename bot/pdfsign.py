"""Remplir et signer un PDF soi-même, entièrement sur le serveur.

- Champs de formulaire (AcroForm) remplis avec pypdf ; sinon, texte posé à des coordonnées (repérées avec pypdfium2).
- Signature : image enregistrée une fois (/ma_signature), fond retiré, gardée dans data/signature.png (600).
  Elle n'est jamais envoyée à Claude : seul le PDF final et son aperçu partent, vers Telegram.
- Coordonnées en points PDF (1/72 de pouce), origine en BAS à gauche de la page.
"""
from __future__ import annotations

import io
import os
from datetime import datetime
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
SIGNATURE = DATA_DIR / "signature.png"


# ---------- signature ----------

def save_signature(image_bytes: bytes) -> tuple[int, int]:
    """Retire le fond (papier clair) et recadre ; encre conservée en gris foncé/bleu. Renvoie la taille."""
    img = Image.open(io.BytesIO(image_bytes)).convert("RGBA")
    gray = img.convert("L")
    w, h = img.size
    px, gp = img.load(), gray.load()
    for y in range(h):
        for x in range(w):
            v = gp[x, y]
            if v > 170:                                   # papier : transparent
                px[x, y] = (0, 0, 0, 0)
            else:                                         # encre : opacité selon la noirceur
                r, g, b, _ = px[x, y]
                px[x, y] = (r, g, b, min(255, int((170 - v) * 2.2) + 60))
    bbox = img.getbbox()
    if not bbox:
        raise ValueError("je ne vois pas de signature sur cette image (fond trop sombre ?)")
    img = img.crop(bbox)
    if img.width > 1200:
        img = img.resize((1200, int(img.height * 1200 / img.width)))
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    fd = os.open(SIGNATURE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(buf.getvalue())
    return img.size


def has_signature() -> bool:
    return SIGNATURE.exists()


# ---------- lecture ----------

def inspect(data: bytes) -> dict:
    """Pages (taille), champs de formulaire et début du texte de chaque page."""
    reader = PdfReader(io.BytesIO(data))
    fields = []
    for name, f in (reader.get_fields() or {}).items():
        ftype = {"/Tx": "texte", "/Btn": "case/bouton", "/Ch": "liste", "/Sig": "signature"}.get(f.get("/FT"), str(f.get("/FT")))
        entry = {"nom": name, "type": ftype, "valeur": str(f.get("/V", ""))[:80]}
        states = f.get("/_States_")
        if states:
            entry["valeurs_possibles"] = [str(s) for s in states]
        if f.get("/TU"):
            entry["libelle"] = str(f.get("/TU"))[:120]
        fields.append(entry)
    doc = pdfium.PdfDocument(data)
    pages = []
    for i in range(len(doc)):
        page = doc[i]
        w, h = page.get_size()
        text = page.get_textpage().get_text_range()
        pages.append({"page": i + 1, "largeur_pt": round(w), "hauteur_pt": round(h), "texte_debut": text[:1200]})
    return {"pages": pages, "champs": fields[:150], "nb_champs": len(fields)}


def find_text(data: bytes, query: str, max_hits: int = 20) -> list[dict]:
    """Positions d'un texte (libellé) : rectangle en points PDF, origine en bas à gauche."""
    doc = pdfium.PdfDocument(data)
    hits = []
    for i in range(len(doc)):
        tp = doc[i].get_textpage()
        searcher = tp.search(query, match_case=False)
        while len(hits) < max_hits:
            res = searcher.get_next()
            if not res:
                break
            idx, count = res
            boxes = [tp.get_charbox(j) for j in range(idx, idx + count)]
            left = min(b[0] for b in boxes)
            bottom = min(b[1] for b in boxes)
            right = max(b[2] for b in boxes)
            top = max(b[3] for b in boxes)
            hits.append({"page": i + 1, "x_gauche": round(left, 1), "y_bas": round(bottom, 1),
                         "x_droite": round(right, 1), "y_haut": round(top, 1)})
    return hits


# ---------- écriture ----------

def fill(data: bytes, fields: dict | None = None, texts: list | None = None, signature: dict | None = None,
         flatten_hint: bool = True) -> bytes:
    """Remplit les champs, pose des textes et la signature. Renvoie le nouveau PDF."""
    reader = PdfReader(io.BytesIO(data))
    writer = PdfWriter(clone_from=reader)
    if fields:
        for page in writer.pages:
            # auto_regenerate : pypdf dessine l'apparence des champs, pour que tout lecteur (téléphone inclus) les affiche
            writer.update_page_form_field_values(page, {k: str(v) for k, v in fields.items()}, auto_regenerate=True)
        writer.set_need_appearances_writer(True)
    overlays: dict[int, list] = {}
    for t in texts or []:
        overlays.setdefault(int(t["page"]), []).append(("text", t))
    if signature:
        if not SIGNATURE.exists():
            raise ValueError("aucune signature enregistrée : envoie d'abord ta signature avec /ma_signature")
        overlays.setdefault(int(signature["page"]), []).append(("sig", signature))
    for pno, items in overlays.items():
        if not 1 <= pno <= len(writer.pages):
            raise ValueError(f"page {pno} inexistante")
        page = writer.pages[pno - 1]
        w, h = float(page.mediabox.width), float(page.mediabox.height)
        buf = io.BytesIO()
        c = canvas.Canvas(buf, pagesize=(w, h))
        for kind, it in items:
            if kind == "text":
                c.setFont("Helvetica", float(it.get("size", 10)))
                c.drawString(float(it["x"]), float(it["y"]), str(it["text"]))
            else:
                sig = Image.open(SIGNATURE)
                width = float(it.get("width", 120))
                height = width * sig.height / sig.width
                c.drawImage(ImageReader(str(SIGNATURE)), float(it["x"]), float(it["y"]), width=width, height=height,
                            mask="auto")
        c.save()
        page.merge_page(PdfReader(io.BytesIO(buf.getvalue())).pages[0])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def preview(data: bytes, pages: list[int] | None = None, max_pages: int = 3) -> list[bytes]:
    """Aperçu PNG des pages modifiées (ou des premières)."""
    doc = pdfium.PdfDocument(data)
    doc.init_forms()  # nécessaire pour dessiner le contenu des champs de formulaire dans l'aperçu
    nums = pages or list(range(1, min(len(doc), max_pages) + 1))
    out = []
    for n in nums[:max_pages]:
        if 1 <= n <= len(doc):
            img = doc[n - 1].render(scale=1.6, may_draw_forms=True).to_pil()
            buf = io.BytesIO()
            img.convert("RGB").save(buf, "JPEG", quality=85)
            out.append(buf.getvalue())
    return out


def today_fr() -> str:
    return datetime.now().strftime("%d/%m/%Y")
