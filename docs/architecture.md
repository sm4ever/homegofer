# Architecture

`bot/agent.py` is the loop: call Claude, run the requested tools, repeat until there is an answer. Tools are in
`bot/tools.py`; to add one, add an entry to `TOOLS` and a function to `HANDLERS`.

| Container | Role | Holds |
|---|---|---|
| `bot` | Telegram, agent loop, schedules, local databases | Telegram token, pcbridge token |
| `keyproxy` | Adds the API key to allowed Claude API routes | Claude key |
| `browser` | Isolated Chromium, no access to the local network | nothing |
| `browser-perso` | Chromium with your signed-in sessions, viewable in noVNC | VNC password, your sessions |
| `gateway` | Single-use link to take over that browser | VNC password, ntfy token |
| `google` | Calendar, Contacts, Gmail | Google token |
| `homeapi` | Media services, ntfy notifications, flight search | Their keys |
| `homeassistant` | Allowlisted devices | Home Assistant token |
| `printer` | Converts documents and prints over IPP | nothing |
| `pcbridge` | Windows PC: wake, commands, screen | PC agent token |
| `nodbridge` | MCP server for Nod | MCP token, ntfy token, pcbridge token |
| `voice` | faster-whisper and Piper | nothing |
| `qdrant` | Vector store for memories and the vault | your memories |
| `site` | Static public pages | nothing |

## Networks

- `backend` has no Internet access. It links the bot to the internal services.
- `browsernet` links only the bot and the isolated browser, which cannot reach the memory, voice or key containers.
- `persoctl` links the bot, the gateway and the signed-in browser.
- `pcbridge` uses the host network, because Wake-on-LAN needs LAN broadcasts. It accepts only Docker addresses with the right token.

## Data

Conversations, tasks, files and budgets are in `data/` (mostly SQLite); vectors are in `qdrant/`. Embeddings come from Ollama.
