# Usage

Talk to the bot normally, in French. A voice message gets a voice reply. With a photo or a PDF, the caption is your question.

| Command | What it does |
|---|---|
| `/reset` | New conversation (memories are kept) |
| `/souvenirs` | What it remembers about you |
| `/local <question>` | Answer from the local Ollama model, no tools |
| `/opus <question>` | Answer from the stronger, more expensive model |
| `/taches`, `/annuler <n°>` | List or cancel reminders and scheduled tasks |
| `/briefing` | Morning briefing: time, on or off |
| `/missions`, `/stop <n°>` | Long-running goals |
| `/proactif on\|off` | Proactive suggestions |
| `/oublie` | Forget a learned habit |
| `/colis`, `/abonnements`, `/budget`, `/coffre` | Parcels, subscriptions, budget, document vault |
| `/ma_signature` | Save your signature for PDFs |
| `/navigateur`, `/connexion <site>` | Take over the signed-in browser |
| `/pc etat\|on\|off\|capture\|stop` | Windows PC |
| `/cout` | Estimated Claude cost, today and this month |

## Reminders and tasks

Ask in plain words: « rappelle-moi demain à 9h d'appeler le garage », « surveille cette page toutes les heures ».

- A **reminder** sends its text as is. An **agent task** runs the instruction with tools, and stays silent if there is nothing to say.
- Repeats: once, daily, weekdays, weekly, monthly, or every N minutes (at least 5 for a reminder, 30 for an agent task).
- At most 30 active tasks. Reminders missed during downtime are sent on restart; agent tasks more than 3 hours late are skipped.
- Tasks cannot create other tasks, send e-mail, print, or control the PC or the signed-in browser.

## Models

`CLAUDE_MODEL` handles conversation and `TASK_MODEL` background work. `HARD_MODEL` is used only for `/opus`, when the main
model asks for help, or when it runs out of steps, up to `OPUS_DAILY_MAX` times a day. Its answers start with 🧠.
