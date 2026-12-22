"""À lancer UNE fois sur ton poste : ouvre le navigateur pour autoriser HomeGofer sur ton compte Google,
puis écrit secrets/google_token (lu seulement par le conteneur homegofer-google).

    python3 -m venv /tmp/gauth && /tmp/gauth/bin/pip install google-auth-oauthlib
    /tmp/gauth/bin/python services/google/authorize.py secrets/google_client.json secrets/google_token
"""
import json
import os
import sys

from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",  # lire et créer des événements
    "https://www.googleapis.com/auth/gmail.readonly",    # chercher et lire les mails
    "https://www.googleapis.com/auth/gmail.compose",     # créer des brouillons, envoyer après Confirmer
    "https://www.googleapis.com/auth/contacts.readonly", # anniversaires et coordonnées (lecture seule)
]

client_file, token_file = sys.argv[1], sys.argv[2]
creds = InstalledAppFlow.from_client_secrets_file(client_file, SCOPES).run_local_server(port=0, open_browser=True)
if not creds.refresh_token:
    sys.exit("Pas de refresh token reçu : supprime l'accès HomeGofer dans myaccount.google.com/permissions et relance.")
fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump({"client_id": creds.client_id, "client_secret": creds.client_secret,
               "refresh_token": creds.refresh_token}, f)
print(f"OK : accès enregistré dans {token_file} (ne pas le partager).")
