# Security

HomeGofer gives an AI model access to private data and real actions. Assume it can be wrong, and that any page, e-mail or
document it reads may try to give it instructions.

## Rules to follow

- **Keep it off the Internet.** Use it on your LAN or through a VPN. If you publish the browser gateway, put authentication in front of it.
- **Only list yourself** in `TELEGRAM_ALLOWED_USER_IDS`. Anyone listed there controls everything. Protect your Telegram account with two-step verification.
- **Run only what you need**, with tokens that have the fewest possible rights.
- **Set a spending limit** on your Claude account.
- **Never commit** `.env`, `deploy.env` or `secrets/`.
- **Read before you confirm.** The button is the last check.

## What the code enforces

- Each secret is mounted only in the containers that need it. The bot uses a dummy Claude key, and `keyproxy` allows only the message and file routes.
- Printing, PC commands that are not read-only, form submissions in the signed-in browser, and locks or alarms need a single-use token. The service itself issues it, and the bot releases it only when you tap Confirm.
- E-mail, calendar changes and media requests also wait for Confirm, but there the check is made by the bot.
- The signed-in browser visits only allowed sites, never fills in passwords or card details, and refuses payments.
- Most containers run read-only, without Linux capabilities and with `no-new-privileges`. Qdrant is the exception.

## Known limits

- What the bot reads is sent to the Claude API. Only `/local` stays on your machines.
- The model can still leak or misuse information it has legitimately read, for example through a web request.
- Read-only PC commands run without confirmation, and can read any file your Windows user can.
- Port 6080 (noVNC) is protected only by a password that VNC cuts to 8 characters, over plain HTTP. Restrict it to trusted devices.
- `secrets/`, `data/` and the browser profile are not encrypted on disk.
- There has been no independent security review.
