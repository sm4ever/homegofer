"""homegofer-printer : seul conteneur qui peut joindre l'imprimante du réseau local (IPP, port 631).

Le bot (réseau backend, sans accès au LAN) appelle :
  GET  /status          état de l'imprimante, encre, formats acceptés
  POST /print           {name, data_base64, copies, sides, color, page_ranges, task_mode, confirm_token}
  GET  /job/<id>        état d'un travail d'impression
Garde-fous appliqués ICI, quoi que demande le bot :
- jamais depuis une tâche planifiée (task_mode) ;
- chaque impression exige un jeton de confirmation à usage unique, lié au contenu exact du fichier et aux options :
  le premier appel renvoie needs_confirm + jeton, le bot ne le remet qu'après le clic Confirmer de l'utilisateur ;
- PDF et images seulement, 30 Mo, 10 copies, 60 pages par travail, 150 pages par jour au plus.
"""
import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import re
import secrets
import struct
import tempfile
import time
from pathlib import Path

import aiohttp
from aiohttp import web

logging.basicConfig(level=logging.INFO, format="%(asctime)s printer %(levelname)s %(message)s")
log = logging.getLogger("printer")

HOST = os.environ.get("PRINTER_HOST", "")
PORT = int(os.environ.get("PRINTER_PORT", "631"))
PATHS = [p for p in os.environ.get("PRINTER_PATH", "/ipp/print,/ipp,/ipp/printer,/").split(",") if p]
MAX_BYTES = 30 * 1024 * 1024
MAX_COPIES = 10
MAX_JOB_PAGES = int(os.environ.get("PRINTER_MAX_JOB_PAGES", "60"))
MAX_DAY_PAGES = int(os.environ.get("PRINTER_MAX_DAY_PAGES", "150"))
STATE = Path(os.environ.get("PRINTER_STATE", "/state"))
CONFIRM_TTL = 3600
DPI = int(os.environ.get("PRINTER_DPI", "600"))

# --- IPP (RFC 8010), juste ce qu'il faut ---
T_OP, T_JOB, T_PRINTER, T_END = 0x01, 0x02, 0x04, 0x03
INTEGER, BOOLEAN, ENUM, RANGE = 0x21, 0x22, 0x23, 0x33
BEG_COL, END_COL, MEMBER = 0x34, 0x37, 0x4A
TEXT, NAME, KEYWORD, URI, CHARSET, LANG, MIME = 0x41, 0x42, 0x44, 0x45, 0x47, 0x48, 0x49
PRINTER_STATES = {3: "prête", 4: "en train d'imprimer", 5: "arrêtée"}
JOB_STATES = {3: "en attente", 4: "en attente (bloqué)", 5: "en cours", 6: "en pause", 7: "annulé",
              8: "interrompu", 9: "terminé"}
_req_id = 0


def _attr(tag: int, name: str, values) -> bytes:
    out = b""
    for i, v in enumerate(values if isinstance(values, list) else [values]):
        if tag in (INTEGER, ENUM):
            raw = struct.pack(">i", v)
        elif tag == BOOLEAN:
            raw = b"\x01" if v else b"\x00"
        elif tag == RANGE:
            raw = struct.pack(">ii", *v)
        else:
            raw = str(v).encode()
        n = name.encode() if i == 0 else b""
        out += struct.pack(">BH", tag, len(n)) + n + struct.pack(">H", len(raw)) + raw
    return out


def _request(op: int, uri: str, op_attrs: list = (), job_attrs: list = ()) -> bytes:
    global _req_id
    _req_id += 1
    body = struct.pack(">BBHI", 2, 0, op, _req_id) + bytes([T_OP])
    body += _attr(CHARSET, "attributes-charset", "utf-8") + _attr(LANG, "attributes-natural-language", "fr")
    body += _attr(URI, "printer-uri", uri)
    for a in op_attrs:
        body += _attr(*a)
    if job_attrs:
        body += bytes([T_JOB])
        for a in job_attrs:
            body += _attr(*a)
    return body + bytes([T_END])


def _parse(data: bytes) -> tuple[int, dict]:
    """Renvoie (status-code, {nom: [valeurs]}) ; les collections sont ignorées (sauf leur nom)."""
    status = struct.unpack(">H", data[2:4])[0]
    attrs: dict[str, list] = {}
    i, name, depth = 8, "", 0
    while i < len(data):
        tag = data[i]
        i += 1
        if tag == T_END:
            break
        if tag < 0x10:  # délimiteur de groupe
            continue
        nlen = struct.unpack(">H", data[i:i + 2])[0]
        i += 2
        n = data[i:i + nlen].decode(errors="replace")
        i += nlen
        vlen = struct.unpack(">H", data[i:i + 2])[0]
        i += 2
        raw = data[i:i + vlen]
        i += vlen
        if tag == BEG_COL:
            if depth == 0 and n:
                name = n
                attrs.setdefault(name, [])
            depth += 1
            continue
        if tag == END_COL:
            depth -= 1
            continue
        if depth or tag == MEMBER:
            continue
        if n:
            name = n
        if tag in (INTEGER, ENUM) and vlen == 4:
            val = struct.unpack(">i", raw)[0]
        elif tag == BOOLEAN:
            val = raw == b"\x01"
        elif tag < 0x20:
            val = None  # hors bande (unknown, no-value…)
        elif tag in (0x30, 0x31, 0x32, RANGE):
            val = raw.hex()
        else:
            val = raw.decode(errors="replace")
        attrs.setdefault(name, []).append(val)
    return status, attrs


class Printer:
    def __init__(self) -> None:
        self.path: str | None = None
        self.tokens: dict[str, dict] = {}

    def uri(self, path: str | None = None) -> str:
        return f"ipp://{HOST}:{PORT}{path or self.path or PATHS[0]}"

    async def _post(self, path: str, body: bytes, timeout: float = 30) -> tuple[int, dict]:
        url = f"http://{HOST}:{PORT}{path}"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as http:
            async with http.post(url, data=body, headers={"Content-Type": "application/ipp"}) as r:
                if r.status != 200:
                    raise RuntimeError(f"HTTP {r.status} sur {path}")
                return _parse(await r.read())

    async def attributes(self, wanted: list[str] | None = None) -> dict:
        req = [(KEYWORD, "requested-attributes", wanted or ["all"])]
        paths = [self.path] if self.path else PATHS
        last = "aucune réponse"
        for path in paths:
            try:
                st, attrs = await self._post(path, _request(0x000B, self.uri(path), req), timeout=10)
            except (aiohttp.ClientError, TimeoutError, OSError, RuntimeError) as exc:
                last = f"{type(exc).__name__} {exc}"
                continue
            if st < 0x0100:
                self.path = path
                return attrs
            last = f"statut IPP 0x{st:04x} sur {path}"
        raise RuntimeError(f"imprimante {HOST} injoignable en IPP ({last})")

    # --- jetons de confirmation ---
    def make_token(self, sig: str) -> str:
        now = time.time()
        self.tokens = {k: v for k, v in self.tokens.items() if v["exp"] > now}
        t = secrets.token_urlsafe(16)
        self.tokens[t] = {"sig": sig, "exp": now + CONFIRM_TTL}
        return t

    def use_token(self, token: str | None, sig: str) -> bool:
        t = self.tokens.pop(token or "", None)
        return bool(t and t["exp"] > time.time() and secrets.compare_digest(t["sig"], sig))


printer = Printer()


# --- compteur de pages du jour ---
def _day_file() -> Path:
    return STATE / "pages.json"


def pages_today() -> int:
    try:
        d = json.loads(_day_file().read_text())
        return d["count"] if d.get("day") == time.strftime("%Y-%m-%d") else 0
    except (OSError, ValueError, KeyError):
        return 0


def add_pages(n: int) -> None:
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        _day_file().write_text(json.dumps({"day": time.strftime("%Y-%m-%d"), "count": pages_today() + n}))
    except OSError as exc:
        log.warning("compteur de pages non enregistré : %s", exc)


def journal(entry: dict) -> None:
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        with (STATE / "print_log.jsonl").open("a") as f:
            f.write(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S"), **entry}, ensure_ascii=False) + "\n")
    except OSError:
        pass


# --- documents ---
def sniff(data: bytes) -> str | None:
    if data.startswith(b"%PDF"):
        return "application/pdf"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG"):
        return "image/png"
    return None


def count_pages(pdf: bytes) -> int:
    return len(re.findall(rb"/Type\s*/Page[^s]", pdf)) or 1


def image_to_pdf(data: bytes) -> bytes:
    from PIL import Image, ImageOps
    img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    if img.width > img.height:  # paysage : on tourne pour remplir l'A4
        img = img.rotate(90, expand=True)
    page_w, page_h = 2480, 3508  # A4 à 300 dpi
    margin = 120
    img.thumbnail((page_w - 2 * margin, page_h - 2 * margin))
    page = Image.new("RGB", (page_w, page_h), "white")
    page.paste(img, ((page_w - img.width) // 2, (page_h - img.height) // 2))
    out = io.BytesIO()
    page.save(out, "PDF", resolution=300)
    return out.getvalue()


async def _gs(pdf: bytes, args: list[str]) -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        src, dst = Path(tmp) / "in.pdf", Path(tmp) / "out.bin"
        src.write_bytes(pdf)
        proc = await asyncio.create_subprocess_exec(
            "gs", "-q", "-dSAFER", "-dBATCH", "-dNOPAUSE", "-sPAPERSIZE=a4", "-dFIXEDMEDIA", "-dPDFFitPage",
            *args, f"-sOutputFile={dst}", str(src),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        _, err = await asyncio.wait_for(proc.communicate(), timeout=180)
        if proc.returncode != 0:
            raise RuntimeError(f"conversion impossible : {err.decode(errors='replace')[-300:]}")
        return dst.read_bytes()


async def render(pdf: bytes, formats: list[str], color: bool, page_list: str | None) -> tuple[bytes, str]:
    """Choisit le format que l'imprimante accepte : PDF tel quel si possible, sinon conversion ghostscript.
    Le choix des pages est fait ici (ghostscript -sPageList) : beaucoup d'imprimantes ignorent page-ranges."""
    if page_list:
        pdf = await _gs(pdf, ["-sDEVICE=pdfwrite", f"-sPageList={page_list}"])
    if "application/pdf" in formats:
        return pdf, "application/pdf"
    if "image/pwg-raster" in formats:
        cs = ["-dcupsColorSpace=19", "-dcupsBitsPerColor=8"] if color else ["-dcupsColorSpace=18", "-dcupsBitsPerColor=8"]
        return await _gs(pdf, ["-sDEVICE=pwgraster", f"-r{DPI}", *cs]), "image/pwg-raster"
    if "image/urf" in formats:
        return await _gs(pdf, ["-sDEVICE=urfrgb" if color else "-sDEVICE=urfgray", f"-r{DPI}"]), "image/urf"
    if "application/postscript" in formats:
        return await _gs(pdf, ["-sDEVICE=ps2write"]), "application/postscript"
    if any("pcl" in f for f in formats):
        return await _gs(pdf, ["-sDEVICE=pxlcolor" if color else "-sDEVICE=pxlmono", f"-r{DPI}"]), \
            next(f for f in formats if "pcl" in f)
    raise RuntimeError(f"aucun format compatible (l'imprimante accepte : {', '.join(formats)})")


def summarize(attrs: dict) -> dict:
    def one(k):
        v = attrs.get(k) or [None]
        return v[0]
    levels = attrs.get("marker-levels") or []
    names = attrs.get("marker-names") or []
    ink = {n: (f"{l} %" if isinstance(l, int) and l >= 0 else "?") for n, l in zip(names, levels)}
    reasons = [r for r in attrs.get("printer-state-reasons") or [] if r and r != "none"]
    return {
        "modèle": one("printer-make-and-model") or one("printer-info"),
        "état": PRINTER_STATES.get(one("printer-state"), one("printer-state")),
        "alertes": reasons,
        "message": one("printer-state-message"),
        "encre_toner": ink,
        "formats": attrs.get("document-format-supported") or [],
        "papier_par_défaut": one("media-default"),
        "recto_verso": [s for s in attrs.get("sides-supported") or [] if s],
        "couleur": [c for c in attrs.get("print-color-mode-supported") or [] if c],
        "travaux_en_attente": one("queued-job-count"),
        "pages_imprimées_aujourd_hui": pages_today(),
        "limite_pages_par_jour": MAX_DAY_PAGES,
    }


STATUS_ATTRS = ["printer-make-and-model", "printer-info", "printer-state", "printer-state-reasons",
                "printer-state-message", "marker-names", "marker-levels", "document-format-supported",
                "media-default", "sides-supported", "print-color-mode-supported", "queued-job-count",
                "copies-supported", "page-ranges-supported"]


async def status(_: web.Request) -> web.Response:
    try:
        return web.json_response({"ok": True, **summarize(await printer.attributes(STATUS_ATTRS))})
    except RuntimeError as exc:
        return web.json_response({"ok": False, "error": str(exc)})


def _ranges(spec: str | None, total: int) -> tuple[list[tuple[int, int]], int]:
    if not spec:
        return [], total
    out = []
    for part in re.split(r"[,\s]+", spec.strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", part)
        if not m:
            raise ValueError(f"pages invalides : {spec}")
        a, b = int(m.group(1)), int(m.group(2) or m.group(1))
        if a < 1 or b < a:
            raise ValueError(f"pages invalides : {spec}")
        out.append((a, min(b, total)))
    out = [(a, b) for a, b in out if a <= total]
    if not out:
        raise ValueError(f"le document n'a que {total} page(s)")
    return out, sum(b - a + 1 for a, b in out)


async def do_print(request: web.Request) -> web.Response:
    body = await request.json()
    if body.get("task_mode"):
        return web.json_response({"ok": False, "error": "impression interdite depuis une tâche planifiée"})
    try:
        data = base64.b64decode(body.get("data_base64") or "", validate=True)
    except ValueError:
        return web.json_response({"ok": False, "error": "données illisibles"})
    if not data or len(data) > MAX_BYTES:
        return web.json_response({"ok": False, "error": "fichier vide ou trop gros (30 Mo au plus)"})
    kind = sniff(data)
    if not kind:
        return web.json_response({"ok": False, "error": "seuls les PDF, JPEG et PNG s'impriment (convertis d'abord en PDF)"})
    name = re.sub(r"[^\w .,()-]", "_", str(body.get("name") or "document"))[:80]
    copies = int(body.get("copies") or 1)
    sides = body.get("sides") or "one-sided"
    color = body.get("color", "color") != "monochrome"
    if not 1 <= copies <= MAX_COPIES:
        return web.json_response({"ok": False, "error": f"de 1 à {MAX_COPIES} copies"})
    if sides not in ("one-sided", "two-sided-long-edge", "two-sided-short-edge"):
        return web.json_response({"ok": False, "error": "sides : one-sided, two-sided-long-edge ou two-sided-short-edge"})
    try:
        pdf = data if kind == "application/pdf" else image_to_pdf(data)
        total = count_pages(pdf)
        ranges, sel = _ranges(body.get("page_ranges"), total)
    except (ValueError, OSError) as exc:
        return web.json_response({"ok": False, "error": str(exc)})
    sheets = sel * copies
    if sel > MAX_JOB_PAGES:
        return web.json_response({"ok": False, "error": f"{sel} pages : {MAX_JOB_PAGES} au plus par impression"})
    if pages_today() + sheets > MAX_DAY_PAGES:
        return web.json_response({"ok": False, "error": f"limite de {MAX_DAY_PAGES} pages par jour atteinte"})

    sig = hashlib.sha256(data + json.dumps([name, copies, sides, color, ranges]).encode()).hexdigest()
    if not printer.use_token(body.get("confirm_token"), sig):
        mode = "couleur" if color else "noir et blanc"
        rv = {"one-sided": "recto", "two-sided-long-edge": "recto verso", "two-sided-short-edge": "recto verso (bord court)"}[sides]
        pages = f"pages {body['page_ranges']}" if ranges else f"{total} page(s)"
        return web.json_response({"ok": False, "needs_confirm": True, "token": printer.make_token(sig),
                                  "summary": f"Imprimer « {name} » ({pages}, {copies} copie(s), {rv}, {mode}) "
                                             f"sur l'imprimante de la maison ?"})
    try:
        attrs = await printer.attributes(["document-format-supported", "sides-supported",
                                          "print-color-mode-supported", "printer-state", "printer-state-reasons"])
        formats = attrs.get("document-format-supported") or []
        modes = attrs.get("print-color-mode-supported") or []
        color = color and "color" in modes  # imprimante noir et blanc : niveaux de gris
        page_list = ",".join(f"{a}-{b}" if a != b else str(a) for a, b in ranges) or None
        doc, fmt = await render(pdf, formats, color, page_list)
        job = [(INTEGER, "copies", copies)]
        if sides in (attrs.get("sides-supported") or []):
            job.append((KEYWORD, "sides", sides))
        want = "color" if color else "monochrome"
        if want in modes:
            job.append((KEYWORD, "print-color-mode", want))
        req = _request(0x0002, printer.uri(), [(NAME, "requesting-user-name", "homegofer"), (NAME, "job-name", name),
                                               (MIME, "document-format", fmt)], job)
        st, res = await printer._post(printer.path or PATHS[0], req + doc, timeout=300)
    except (RuntimeError, aiohttp.ClientError, TimeoutError, OSError) as exc:
        log.warning("impression échouée : %s", exc)
        return web.json_response({"ok": False, "error": str(exc)})
    if st >= 0x0100:
        msg = (res.get("status-message") or [""])[0]
        return web.json_response({"ok": False, "error": f"l'imprimante a refusé (0x{st:04x}) {msg}".strip()})
    add_pages(sheets)
    job_id = (res.get("job-id") or [None])[0]
    journal({"name": name, "pages": sel, "copies": copies, "format": fmt, "job_id": job_id})
    log.info("travail %s envoyé : %s, %d page(s) x %d, %s", job_id, name, sel, copies, fmt)
    return web.json_response({"ok": True, "job_id": job_id, "format_envoyé": fmt, "pages": sel, "copies": copies,
                              "état": JOB_STATES.get((res.get("job-state") or [None])[0], "envoyé")})


async def job_status(request: web.Request) -> web.Response:
    try:
        job_id = int(request.match_info["job_id"])
        req = _request(0x0009, printer.uri(), [(INTEGER, "job-id", job_id),
                                               (KEYWORD, "requested-attributes",
                                                ["job-state", "job-state-reasons", "job-impressions-completed"])])
        if not printer.path:
            await printer.attributes(["printer-state"])
        st, res = await printer._post(printer.path, req)
    except (ValueError, RuntimeError, aiohttp.ClientError, TimeoutError, OSError) as exc:
        return web.json_response({"ok": False, "error": str(exc)})
    if st >= 0x0100:
        return web.json_response({"ok": False, "error": f"travail introuvable (0x{st:04x})"})
    return web.json_response({"ok": True, "état": JOB_STATES.get((res.get("job-state") or [None])[0], "?"),
                              "raisons": res.get("job-state-reasons") or [],
                              "pages_faites": (res.get("job-impressions-completed") or [None])[0]})


app = web.Application(client_max_size=45 * 1024 * 1024)
app.add_routes([web.get("/status", status), web.post("/print", do_print), web.get("/job/{job_id}", job_status)])

if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=8080, access_log=None)
