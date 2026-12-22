"""homegofer-google : seul conteneur qui détient l'accès Google de l'utilisateur.

Le bot l'appelle sur http://google:8000/act avec une action limitée. Aucune action ne peut envoyer,
supprimer ou partager : agenda (lire, créer) et Gmail (chercher, lire, créer un brouillon).
"""
import base64
import json
import logging
import os
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import getaddresses
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("homegofer.google")

TOKEN_FILE = os.environ.get("GOOGLE_TOKEN_FILE", "/run/secrets/google_token")
TZ_NAME = os.environ.get("TZ", "Europe/Paris")
TZ = ZoneInfo(TZ_NAME)
CAL = "https://www.googleapis.com/calendar/v3"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
MAX_BODY = 8000
MAX_ATTACHMENT = 20 * 1024 * 1024


class Google:
    def __init__(self) -> None:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            info = json.load(f)
        self.client_id = info["client_id"]
        self.client_secret = info["client_secret"]
        self.refresh_token = info["refresh_token"]
        self.access_token = ""
        self.expires = 0.0
        self.http: aiohttp.ClientSession | None = None

    async def session(self) -> aiohttp.ClientSession:
        if self.http is None:
            self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        return self.http

    async def token(self) -> str:
        if time.time() < self.expires - 60:
            return self.access_token
        http = await self.session()
        async with http.post("https://oauth2.googleapis.com/token", data={
            "client_id": self.client_id, "client_secret": self.client_secret,
            "refresh_token": self.refresh_token, "grant_type": "refresh_token"}) as resp:
            data = await resp.json()
        if "access_token" not in data:
            # ne jamais logguer la réponse complète : on ne garde que le code d'erreur
            raise RuntimeError(f"accès Google refusé ({data.get('error', resp.status)}) : relancer authorize.py")
        self.access_token = data["access_token"]
        self.expires = time.time() + int(data.get("expires_in", 3600))
        return self.access_token

    async def call(self, method: str, url: str, **kw) -> dict:
        http = await self.session()
        headers = {"Authorization": f"Bearer {await self.token()}"}
        async with http.request(method, url, headers=headers, **kw) as resp:
            data = await resp.json(content_type=None) if resp.content_length != 0 else {}
            if resp.status >= 400:
                msg = (data or {}).get("error", {})
                raise RuntimeError(f"Google {resp.status} : {msg.get('message', msg) if isinstance(msg, dict) else msg}")
            return data or {}


google: Google | None = None


def _local(text: str) -> datetime:
    dt = datetime.fromisoformat(text.strip().replace(" ", "T"))
    return dt if dt.tzinfo else dt.replace(tzinfo=TZ)


def _fmt_event(e: dict) -> dict:
    start, end = e.get("start", {}), e.get("end", {})
    if "date" in end and "dateTime" not in end:
        # Événement sur la journée entière : Google donne une fin EXCLUSIVE (lendemain du dernier jour).
        # On affiche le dernier jour inclus, pour ne jamais lire « 21 » pour un séjour qui finit le 20.
        last = (datetime.fromisoformat(end["date"]) - timedelta(days=1)).date().isoformat()
        return {"id": e.get("id"), "titre": e.get("summary", "(sans titre)"), "journee_entiere": True,
                "premier_jour": start.get("date"), "dernier_jour_inclus": last,
                "lieu": e.get("location", ""), "description": (e.get("description") or "")[:300]}
    return {"id": e.get("id"), "titre": e.get("summary", "(sans titre)"),
            "debut": start.get("dateTime", start.get("date")), "fin": end.get("dateTime", end.get("date")),
            "lieu": e.get("location", ""), "description": (e.get("description") or "")[:300],
            "participants": [a.get("email") for a in e.get("attendees", []) if not a.get("self")][:10],
            "visio": (e.get("hangoutLink") or "")}


async def calendar_list(a: dict) -> dict:
    start = _local(a["from"]) if a.get("from") else datetime.now(TZ)
    days = max(1, min(int(a.get("days", 7)), 60))
    query = a.get("query", "")
    params = {"timeMin": start.isoformat(), "timeMax": (start + timedelta(days=days)).isoformat(),
              "singleEvents": "true", "orderBy": "startTime", "maxResults": "50", "timeZone": TZ_NAME}
    if query:
        params["q"] = query
    data = await google.call("GET", f"{CAL}/calendars/primary/events", params=params)
    return {"evenements": [_fmt_event(e) for e in data.get("items", [])]}


async def calendar_create(a: dict) -> dict:
    title = a["title"].strip()
    if a.get("all_day"):
        day = _local(a["start"]).date()
        end_day = _local(a["end"]).date() if a.get("end") else day
        body = {"start": {"date": day.isoformat()}, "end": {"date": (end_day + timedelta(days=1)).isoformat()}}
    else:
        start = _local(a["start"])
        end = _local(a["end"]) if a.get("end") else start + timedelta(hours=1)
        if end <= start:
            raise ValueError("la fin doit être après le début")
        body = {"start": {"dateTime": start.isoformat(), "timeZone": TZ_NAME},
                "end": {"dateTime": end.isoformat(), "timeZone": TZ_NAME}}
    body["summary"] = title
    for key, field in (("location", "location"), ("description", "description")):
        if a.get(key):
            body[field] = a[key]
    # Pas d'invités : créer un événement ne doit jamais envoyer d'e-mail à quelqu'un.
    data = await google.call("POST", f"{CAL}/calendars/primary/events", json=body, params={"sendUpdates": "none"})
    return {"cree": _fmt_event(data), "lien": data.get("htmlLink", "")}


def _header(msg: dict, name: str) -> str:
    for h in msg.get("payload", {}).get("headers", []):
        if h["name"].lower() == name.lower():
            return h["value"]
    return ""


class _Text(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in ("br", "p", "div", "tr", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def _body(payload: dict) -> str:
    """Texte du mail : partie text/plain si possible, sinon HTML converti en texte."""
    plain, html = [], []

    def walk(part):
        mime, data = part.get("mimeType", ""), part.get("body", {}).get("data")
        if data and mime == "text/plain":
            plain.append(base64.urlsafe_b64decode(data).decode("utf-8", "replace"))
        elif data and mime == "text/html":
            html.append(base64.urlsafe_b64decode(data).decode("utf-8", "replace"))
        for sub in part.get("parts", []) or []:
            walk(sub)

    walk(payload)
    if plain:
        text = "\n".join(plain)
    else:
        parser = _Text()
        parser.feed("\n".join(html))
        text = "".join(parser.parts)
    lines = [l.strip() for l in text.splitlines()]
    text = "\n".join(l for i, l in enumerate(lines) if l or (i and lines[i - 1]))
    return text[:MAX_BODY] + ("\n[tronqué]" if len(text) > MAX_BODY else "")


async def gmail_search(a: dict) -> dict:
    n = max(1, min(int(a.get("max", 10)), 25))
    data = await google.call("GET", f"{GMAIL}/messages", params={"q": a.get("query", "in:inbox"), "maxResults": str(n)})
    out = []
    for item in data.get("messages", []):
        msg = await google.call("GET", f"{GMAIL}/messages/{item['id']}", params=[
            ("format", "metadata"), ("metadataHeaders", "From"), ("metadataHeaders", "Subject"),
            ("metadataHeaders", "Date")])
        out.append({"id": msg["id"], "de": _header(msg, "From"), "sujet": _header(msg, "Subject"),
                    "date": _header(msg, "Date"), "extrait": msg.get("snippet", ""),
                    "non_lu": "UNREAD" in msg.get("labelIds", [])})
    return {"mails": out}


def _attachments(payload: dict) -> list[dict]:
    out = []

    def walk(part):
        body = part.get("body", {})
        if part.get("filename") and body.get("attachmentId"):
            # Gmail change l'attachmentId à chaque lecture du mail : on expose le partId, qui lui est stable.
            out.append({"attachment_id": part.get("partId", ""), "nom": part["filename"],
                        "type": part.get("mimeType", ""), "taille": body.get("size", 0),
                        "_gmail_id": body["attachmentId"]})
        for sub in part.get("parts", []) or []:
            walk(sub)

    walk(payload)
    return out


def _public(parts: list[dict]) -> list[dict]:
    return [{k: v for k, v in p.items() if not k.startswith("_")} for p in parts]


async def gmail_read(a: dict) -> dict:
    msg = await google.call("GET", f"{GMAIL}/messages/{a['id']}", params={"format": "full"})
    return {"id": msg["id"], "thread_id": msg.get("threadId"), "de": _header(msg, "From"),
            "a": _header(msg, "To"), "sujet": _header(msg, "Subject"), "date": _header(msg, "Date"),
            "texte": _body(msg.get("payload", {})), "pieces_jointes": _public(_attachments(msg.get("payload", {})))}


async def gmail_attachments(a: dict) -> dict:
    msg = await google.call("GET", f"{GMAIL}/messages/{a['id']}", params={"format": "full"})
    return {"id": msg["id"], "sujet": _header(msg, "Subject"), "pieces_jointes": _public(_attachments(msg.get("payload", {})))}


async def gmail_attachment_get(a: dict) -> dict:
    """Renvoie le fichier au bot (qui l'enregistre) ; lecture seule."""
    msg = await google.call("GET", f"{GMAIL}/messages/{a['id']}", params={"format": "full"})
    meta = next((p for p in _attachments(msg.get("payload", {})) if p["attachment_id"] == a["attachment_id"]), None)
    if not meta:
        raise ValueError("pièce jointe introuvable dans ce mail")
    if meta["taille"] > MAX_ATTACHMENT:
        raise ValueError(f"pièce jointe trop grosse ({meta['taille'] // 1_048_576} Mo, maximum 20 Mo)")
    data = await google.call("GET", f"{GMAIL}/messages/{a['id']}/attachments/{meta['_gmail_id']}")
    return {"nom": meta["nom"], "type": meta["type"], "taille": meta["taille"], "data_base64": data.get("data", "")}


async def build_message(a: dict) -> tuple[dict, dict]:
    """Construit le mail (MIME) : à, cc, objet, texte, réponse dans un fil, pièces jointes (base64)."""
    email = EmailMessage()
    to = (a.get("to") or "").strip()
    cc = (a.get("cc") or "").strip()
    subject = (a.get("subject") or "").strip()
    thread_id = None
    if a.get("reply_to_id"):
        orig = await google.call("GET", f"{GMAIL}/messages/{a['reply_to_id']}", params=[
            ("format", "metadata"), ("metadataHeaders", "From"), ("metadataHeaders", "Subject"),
            ("metadataHeaders", "Message-ID"), ("metadataHeaders", "Reply-To")])
        thread_id = orig.get("threadId")
        to = to or _header(orig, "Reply-To") or _header(orig, "From")
        osub = _header(orig, "Subject")
        subject = subject or (osub if osub.lower().startswith("re:") else f"Re: {osub}")
        if _header(orig, "Message-ID"):
            email["In-Reply-To"] = _header(orig, "Message-ID")
            email["References"] = _header(orig, "Message-ID")
    if not to or not [addr for _, addr in getaddresses([to]) if "@" in addr]:
        raise ValueError("destinataire manquant")
    email["To"], email["Subject"] = to, subject
    if cc:
        email["Cc"] = cc
    email.set_content(a["body"])
    for att in a.get("attachments") or []:
        maintype, _, subtype = (att.get("type") or "application/octet-stream").partition("/")
        email.add_attachment(base64.b64decode(att["data_base64"]), maintype=maintype,
                             subtype=subtype or "octet-stream", filename=att["name"])
    raw = base64.urlsafe_b64encode(email.as_bytes()).decode()
    message = {"raw": raw, **({"threadId": thread_id} if thread_id else {})}
    return message, {"a": to, "cc": cc, "sujet": subject}


async def gmail_draft(a: dict) -> dict:
    message, meta = await build_message(a)
    data = await google.call("POST", f"{GMAIL}/drafts", json={"message": message})
    return {"brouillon": data.get("id"), **meta,
            "note": "Brouillon enregistré dans Gmail, NON envoyé. L'utilisateur l'envoie lui-même, ou demande gmail_send."}


async def gmail_draft_get(a: dict) -> dict:
    """Contenu d'un brouillon (pour afficher exactement ce qui partira avant confirmation)."""
    d = await google.call("GET", f"{GMAIL}/drafts/{a['draft_id']}", params={"format": "full"})
    msg = d.get("message", {})
    payload = msg.get("payload", {})
    return {"draft_id": d.get("id"), "a": _header(msg, "To"), "cc": _header(msg, "Cc"), "sujet": _header(msg, "Subject"),
            "texte": _body(payload), "pieces_jointes": [p["nom"] for p in _attachments(payload)]}


async def gmail_addresses(a: dict) -> dict:
    """Adresses présentes dans un mail (De, À, Cc, Répondre à) : seules autorisées pour une réponse dans ce fil."""
    msg = await google.call("GET", f"{GMAIL}/messages/{a['id']}", params=[
        ("format", "metadata"), ("metadataHeaders", "From"), ("metadataHeaders", "To"),
        ("metadataHeaders", "Cc"), ("metadataHeaders", "Reply-To")])
    raw = [_header(msg, h) for h in ("From", "To", "Cc", "Reply-To")]
    return {"adresses": sorted({addr.lower() for _, addr in getaddresses(raw) if "@" in addr})}


async def gmail_profile(_: dict) -> dict:
    data = await google.call("GET", f"{GMAIL}/profile")
    return {"adresse": data.get("emailAddress", "").lower()}


async def gmail_send(a: dict) -> dict:
    """Envoi réel. Le bot n'appelle cette action qu'après le clic de l'utilisateur sur Confirmer."""
    if a.get("confirmed") is not True:
        raise PermissionError("envoi refusé : confirmation de l'utilisateur absente")
    if a.get("draft_id"):
        data = await google.call("POST", f"{GMAIL}/drafts/send", json={"id": a["draft_id"]})
        return {"envoye": data.get("id"), "note": "Brouillon envoyé."}
    message, meta = await build_message(a)
    data = await google.call("POST", f"{GMAIL}/messages/send", json=message)
    log.info("mail envoyé")  # jamais le destinataire ni le contenu dans les logs
    return {"envoye": data.get("id"), **meta}


PEOPLE = "https://people.googleapis.com/v1"


async def contacts_birthdays(a: dict) -> dict:
    """Contacts qui ont une date d'anniversaire (lecture seule) : nom, jour/mois (année si connue)."""
    out, token = [], None
    for _ in range(10):  # au plus 10 pages de 1000 contacts
        params = {"personFields": "names,birthdays", "pageSize": "1000"}
        if token:
            params["pageToken"] = token
        data = await google.call("GET", f"{PEOPLE}/people/me/connections", params=params)
        for p in data.get("connections", []):
            name = ((p.get("names") or [{}])[0]).get("displayName")
            for b in p.get("birthdays") or []:
                d = b.get("date") or {}
                if name and d.get("month") and d.get("day"):
                    out.append({"nom": name, "jour": d["day"], "mois": d["month"], "annee": d.get("year")})
                    break
        token = data.get("nextPageToken")
        if not token:
            break
    return {"anniversaires": out}


async def contacts_search(a: dict) -> dict:
    data = await google.call("GET", f"{PEOPLE}/people:searchContacts",
                             params={"query": a.get("query", ""), "readMask": "names,emailAddresses,phoneNumbers"})
    res = []
    for r in data.get("results", [])[:10]:
        p = r.get("person", {})
        res.append({"nom": ((p.get("names") or [{}])[0]).get("displayName"),
                    "emails": [e.get("value") for e in p.get("emailAddresses") or []][:3],
                    "telephones": [t.get("value") for t in p.get("phoneNumbers") or []][:2]})
    return {"contacts": res}


ACTIONS = {"calendar_list": calendar_list, "calendar_create": calendar_create,
           "gmail_search": gmail_search, "gmail_read": gmail_read, "gmail_attachments": gmail_attachments,
           "gmail_attachment_get": gmail_attachment_get, "gmail_draft": gmail_draft,
           "gmail_draft_get": gmail_draft_get, "gmail_addresses": gmail_addresses, "gmail_profile": gmail_profile,
           "gmail_send": gmail_send, "contacts_birthdays": contacts_birthdays, "contacts_search": contacts_search}


async def act(request: web.Request) -> web.Response:
    try:
        args = await request.json()
        action = args.pop("action", "")
        if action not in ACTIONS:
            raise ValueError(f"action inconnue : {action}")
        log.info("action %s", action)  # jamais le contenu des mails dans les logs
        return web.json_response({"ok": True, **await ACTIONS[action](args)})
    except Exception as exc:
        log.warning("échec : %s", exc)
        return web.json_response({"ok": False, "error": str(exc)})


async def health(_: web.Request) -> web.Response:
    return web.json_response({"ok": True})


def main() -> None:
    global google
    google = Google()
    app = web.Application(client_max_size=40 * 1024 * 1024)  # pièces jointes jointes à un envoi
    app.add_routes([web.post("/act", act), web.get("/health", health)])
    web.run_app(app, host="0.0.0.0", port=8000, access_log=None)


if __name__ == "__main__":
    main()
