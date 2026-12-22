#!/usr/bin/env bash
# Déploie HomeGofer sur votre serveur depuis ce dépôt (réglages : deploy.env, voir deploy.env.example).
#   ./scripts/deploy.sh              -> copie le code, reconstruit et relance tout ce qui a changé
#   ./scripts/deploy.sh bot          -> ne reconstruit que les services nommés (ex. bot homeapi)
# Les secrets (secrets/), les données (data/, qdrant/) et .env ne sont jamais copiés : ils vivent sur le serveur.
set -euo pipefail

cd "$(dirname "$0")/.."
# shellcheck disable=SC1091
if [[ -f deploy.env ]]; then source ./deploy.env; fi
HOST="${DEPLOY_HOST:?définir DEPLOY_HOST dans deploy.env (voir deploy.env.example)}"
DEST="${DEPLOY_DIR:-/opt/homegofer}"
SSH=(ssh -o BatchMode=yes -p "${DEPLOY_SSH_PORT:-22}")

if [[ -n "$(git status --porcelain)" ]]; then
  echo "Refusé : il y a des modifications non commitées. Commite-les (ou range-les) avant de déployer." >&2
  git status --short >&2
  exit 1
fi

echo "== Copie du code ($(git rev-parse --short HEAD)) vers $HOST:$DEST"
rsync -rlptv --itemize-changes \
  -e "${SSH[*]}" \
  --include .env.example \
  --exclude .git/ --exclude secrets/ --exclude data/ --exclude qdrant/ \
  --exclude .env --exclude deploy.env --exclude '.env.*' \
  --exclude backups/ --exclude '*.bak*' --exclude __pycache__/ --exclude .DS_Store \
  --exclude browser-perso-data/ --exclude homeassistant-data/ --exclude pcbridge-data/ --exclude printer-data/ --exclude nodbridge-data/ \
  ./ "$HOST:$DEST/"
# backup.sh tourne en root (cron) : seul root peut le modifier
"${SSH[@]}" "$HOST" "chown root:root $DEST/scripts/backup.sh && chmod 700 $DEST/scripts/backup.sh"

echo "== Reconstruction et redémarrage ${*:-(tous les services)}"
"${SSH[@]}" "$HOST" "cd $DEST && docker compose up -d --build --remove-orphans $* && docker compose ps"
