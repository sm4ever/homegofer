# Installation

Read [security.md](security.md) first.

## 1. Prepare

- A Linux server with Docker and Docker Compose v2. The memory limits in `docker-compose.yml` add up to about 9 GB; adjust them, and the CPU limits, to your server.
- A Telegram bot: message `@BotFather`, send `/newbot`, keep the token.
- A Claude API key from console.anthropic.com. Set a spending limit there too.
- Ollama, on any machine the server can reach. Run `ollama pull bge-m3` and let it listen on the network (`OLLAMA_HOST=0.0.0.0`). Without Ollama the bot still answers, but has no long-term memory.

Copy this repository to the server, for example to `/opt/homegofer`, then:

```bash
cd /opt/homegofer
cp .env.example .env
```

Set at least `SERVER_IP`, `LAN_NET` and `OLLAMA_URL` in `.env`. Leave `TELEGRAM_ALLOWED_USER_IDS` empty for now.

## 2. Create the secrets

Each secret is a file in `secrets/`. Containers run as fixed user ids, so ownership matters.

| File | Owner | Contents |
|---|---|---|
| `telegram_bot_token` | 99:100 | Token from BotFather |
| `anthropic_api_key` | 1001:1001 | Claude API key |
| `pcbridge_token` | 99:100 | Random, always required: `openssl rand -hex 32` |
| `browser_vnc_password` | 1001:1001 | Random. VNC only uses the first 8 characters |
| `google_token` | 1002:1002 | Created by `authorize.py`, see below |
| `homeapi_keys` | 1002:1002 | JSON: `{"jellyseerr": "…", "sonarr": "…", "radarr": "…", "sabnzbd": "…"}` |
| `serpapi_key` | 1002:1002 | SerpApi key, for flight search |
| `ntfy_token` | 1002:1002 | ntfy token, write-only on `NTFY_TOPIC` |
| `ntfy_token_gateway` | 1001:1001 | Copy of the ntfy token |
| `homeassistant_token` | 1002:1002 | Home Assistant long-lived token |
| `mcp_token` | 99:100 | Random, for the MCP bridge |
| `ntfy_token_nodbridge` | 99:100 | ntfy token that can also read the reply topic |
| `ntfy_reply_topic` | 99:100 | Random topic name that receives Confirm and Refuse taps |

Every file must exist or Compose will not start. For a service you will not use, create an empty file, except for
`pcbridge_token`. Then lock them down, setting the owner from the table on each file:

```bash
chmod 700 secrets && chmod 400 secrets/*
chown 99:100 secrets/telegram_bot_token   # and so on
```

## 3. Create the data folders

Inside `APPDATA_DIR`:

```bash
mkdir -p data qdrant pcbridge-data nodbridge-data printer-data homeassistant-data browser-perso-data
chown 99:100 data pcbridge-data nodbridge-data
chown 1002:1002 printer-data homeassistant-data
chown 1001:1001 browser-perso-data && chmod 700 browser-perso-data
```

## 4. Start

```bash
docker compose up -d --build
```

Send `/start` to the bot. It replies with your Telegram id: put it in `TELEGRAM_ALLOWED_USER_IDS`, then run
`docker compose up -d` again. Until then the bot does nothing else.

A service without a valid key restarts in a loop. Stop the ones you do not use, for example
`docker compose stop homeapi homeassistant nodbridge`. The matching tools will simply report an error. `docker compose up -d` starts them again.

Logs: `docker logs -f homegofer-bot`.

## Optional parts

### Google

1. In Google Cloud, create an OAuth client of type "Desktop app" and enable the Calendar, Gmail and People APIs. Save the client as `secrets/google_client.json` on your own computer, not on the server.
2. On that computer, from the repository:

   ```bash
   python3 -m venv /tmp/gauth && /tmp/gauth/bin/pip install -q google-auth-oauthlib
   /tmp/gauth/bin/python services/google/authorize.py secrets/google_client.json secrets/google_token
   ```
3. Copy `secrets/google_token` to the server, set its owner and mode, and run `docker compose up -d --force-recreate google`.

While the Google app is in test mode, access expires after 7 days. Publishing it requires a home page and a privacy page on
your own domain: templates are in `examples/site/`, served by the `site` container. Edit the contact address first.

### Home Assistant

On first start, `examples/homeassistant-allow.json` is copied to `homeassistant-data/allow.json`. Edit that copy: a device
that is not listed is invisible to the bot. Rules are `read`, `direct` (acts at once) and `confirm`.

### Signed-in browser from outside your home

`gateway` (port 6081) opens the browser with a single-use link. Put it behind a tunnel **with authentication**, such as
Cloudflare Access, and set `LOGIN_PUBLIC_URL`. Never publish port 6080 or 6081 directly.

### Transcription on a GPU

On a Windows PC with an NVIDIA GPU, in an administrator PowerShell:
`powershell -ExecutionPolicy Bypass -File windows/install-whisper.ps1 -Server <SERVER_IP>`. Then set `REMOTE_WHISPER_URL`.
The server's CPU takes over when the PC is off.

### Nod

`nodbridge` lets [Nod](https://github.com/n8n-io/nod) use the PC, home and printer tools through MCP at
`http://<SERVER_IP>:6085/mcp`, with `mcp_token` as Bearer token. A ready-made skill is in [nod-skill.md](nod-skill.md).

## Deploying updates

From your own computer, copy `deploy.env.example` to `deploy.env`, fill it in, commit your changes, then:

```bash
./scripts/deploy.sh              # everything
./scripts/deploy.sh bot homeapi  # only these services
```

It copies the code over SSH and rebuilds. It never copies `.env`, secrets or data, and never deletes files on the server.
