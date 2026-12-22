# HomeGofer

*[Version française](README.fr.md)*

A self-hosted personal assistant you talk to on Telegram. A "gofer" is someone who runs errands for you: this one reads your
mail, watches your calendar, browses the web, controls your home, prints, and asks before doing anything that matters.

It runs on your own server with Docker and uses Claude as its model.

> **⚠️ Read this before installing.** HomeGofer can read your mail and calendar, drive a browser that is signed in to your
> accounts, control your home and run commands on a Windows PC. An AI model can make mistakes, and a web page or an e-mail
> can try to manipulate it (prompt injection). Confirm buttons, allowlists and isolated secrets reduce that risk. They do not
> remove it. Never expose its ports to the Internet, and read [docs/security.md](docs/security.md) first.
>
> This is a personal project, published as is, with no warranty and no support.

## What it does

- **Conversation:** text, voice messages, photos and documents, with long-term memory
- **Web:** search, an isolated browser, and a second browser signed in to your accounts that you can take over
- **Google:** Calendar, Contacts and Gmail (each e-mail is sent only after you tap Confirm)
- **Scheduling:** reminders, recurring tasks, a morning briefing, long-running missions
- **Personal admin:** parcels, subscriptions, trips, budget, a document vault, filling in and signing PDFs
- **Home:** Home Assistant, an IPP printer, a Windows PC (Wake-on-LAN, commands, screen control)
- **Media:** Jellyseerr, Sonarr, Radarr, SABnzbd and qBittorrent

The bot speaks **French**: its prompts, messages and commands, and the code comments, are not translated yet.

## How it works

```
Telegram ──> bot (agent loop) ──> keyproxy ──> Claude API
                 ├──> browser, browser-perso    web
                 ├──> google, homeapi           accounts and media
                 ├──> homeassistant, printer    home
                 ├──> pcbridge                  Windows PC
                 ├──> voice                     speech in and out
                 └──> qdrant                    memory (embeddings from Ollama)
```

Each account or device has its own container, and only that container holds its key. The bot never sees your Claude key.
More in [docs/architecture.md](docs/architecture.md).

## Getting started

You need a Linux server with Docker Compose, a Telegram bot token and a Claude API key. Ollama is needed for memory.

Follow [docs/installation.md](docs/installation.md).

## Repository layout

| Folder | Contents |
|---|---|
| `bot/` | Telegram bot, agent loop and tools |
| `services/` | One folder per container |
| `windows/` | Whisper installer and the HTTP contract for the PC agent |
| `scripts/` | Deployment and encrypted backup |
| `examples/` | Home Assistant allowlist, public pages required by Google |
| `docs/` | [Installation](docs/installation.md), [usage](docs/usage.md), [architecture](docs/architecture.md), [security](docs/security.md), [backup and restore](docs/backup-and-restore.md) |

The Windows PC agent itself is not included, only its [HTTP contract](windows/pc-agent/API.md). PC control does not work
without an agent that implements it.

## License

MIT, see [LICENSE](LICENSE).
