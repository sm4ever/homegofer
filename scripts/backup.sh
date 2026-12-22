#!/bin/bash
# Sauvegarde quotidienne de HomeGofer (et de Nod, s'il est installé), chiffrée. Lancée à 4 h par cron (root).
#
# Contenu : data/ (historique, coffre, suivi, coûts…), qdrant/, secrets/, .env, browser-perso-data/ (profil
# connecté, sans les caches), pcbridge-data/ (jeton de l'agent Windows), homeassistant-data/, docker-compose.yml ;
# Nod : base Postgres (pg_dump), volumes server/workspace/browser, .env et compose de deployment/self-host.
#
# Chiffrement : clé AES-256 aléatoire par sauvegarde, elle-même chiffrée avec la clé PUBLIQUE RSA
# (BACKUP_PUBKEY). La clé PRIVÉE n'est jamais sur le serveur : gardez-la ailleurs.
# Sortie : BACKUP_DIR/AAAAMMJJ-HHMM.{tar.zst.enc,key.enc,sha256} (root, 600, dossier 700),
# 7 dernières gardées. Échec -> notification ntfy ; succès -> une notification discrète le dimanche.
# Restauration : docs/backup-and-restore.md
set -Eeuo pipefail
umask 077

# Réglages par variables d'environnement (à passer dans la ligne cron si besoin). APP doit contenir data/ et qdrant/.
APP="${HOMEGOFER_DIR:-/opt/homegofer}"
NOD="${NOD_DIR:-/opt/nod/deployment/self-host}"
DEST="${BACKUP_DIR:-/var/backups/homegofer}"
PUB="${BACKUP_PUBKEY:-/etc/homegofer/backup.pub.pem}"
KEEP=7
# sujet privé et jeton (écriture seule) de l'utilisateur ntfy « homegofer », gardés sur le serveur
setting() { sed -n "s/^$1=//p" "$APP/.env" 2>/dev/null | sed 's/[[:space:]]*#.*//;s/[[:space:]]*$//' | tail -n 1 || true; }
NTFY_TOPIC=$(setting NTFY_TOPIC)
NTFY_URL=$(setting NTFY_URL); SERVER_IP=$(setting SERVER_IP)
NTFY="${NTFY_URL:-http://${SERVER_IP:-localhost}:8095}/${NTFY_TOPIC:-homegofer}"
NTFY_AUTH=()
[ -r "$APP/secrets/ntfy_token" ] && NTFY_AUTH=(-H "Authorization: Bearer $(cat "$APP/secrets/ntfy_token")")
STAMP=$(date +%Y%m%d-%H%M)
WORK="$DEST/.en-cours-$STAMP"
# conteneurs figés (pause) le temps de la copie, pour des fichiers cohérents (SQLite, Qdrant, profil Chromium)
PAUSE=(homegofer-bot homegofer-qdrant homegofer-pcbridge homegofer-browser-perso nod-server-1 nod-workspace-nod nod-browser-nod)
PAUSED=()
START=$(date +%s)

notify() {  # $1 titre, $2 message, $3 priorité
  curl -s -m 10 "${NTFY_AUTH[@]}" -H "Title: $1" -H "Priority: ${3:-default}" -H "Tags: floppy_disk" -d "$2" "$NTFY" >/dev/null || true
}

unpause_all() {
  for c in "${PAUSED[@]}"; do docker unpause "$c" >/dev/null 2>&1 || true; done
  PAUSED=()
}

fail() {
  unpause_all
  rm -rf "$WORK"
  if [ -n "${KEY:-}" ]; then shred -u "$KEY" 2>/dev/null || rm -f "$KEY"; fi
  rm -f "$DEST/$STAMP".*
  logger -t homegofer-backup "ÉCHEC ligne $1"
  notify "Sauvegarde HomeGofer : ÉCHEC" "La sauvegarde de $STAMP a échoué (ligne $1). Voir le syslog (homegofer-backup)." high
  exit 1
}
trap 'fail $LINENO' ERR

[ -s "$PUB" ] || { echo "clé publique absente : $PUB" >&2; false; }
mkdir -p "$DEST" && chmod 700 "$DEST" && chown root:root "$DEST"
mkdir -p "$WORK"

# Place : au moins 2 Go libres
avail=$(df -Pk "$DEST" | awk 'NR==2{print $4}')
[ "${avail:-0}" -gt 2097152 ] || { echo "moins de 2 Go libres" >&2; false; }

# 1) Nod : dump Postgres cohérent sans arrêt
if docker ps --format '{{.Names}}' | grep -qx nod-postgres-1; then
  docker exec nod-postgres-1 pg_dump -U nod -d nod --clean --if-exists | zstd -q -T0 -10 > "$WORK/nod-postgres.sql.zst"
fi

# 2) Copie figée
for c in "${PAUSE[@]}"; do
  if docker ps --format '{{.Names}}' | grep -qx "$c" && docker pause "$c" >/dev/null 2>&1; then PAUSED+=("$c"); fi
done

vol() { docker volume inspect -f '{{.Mountpoint}}' "$1" 2>/dev/null || true; }
mkdir -p "$WORK/nod-volumes"
for v in nod_server-data nod_workspace-data nod_browser-data $(docker volume ls -q | grep -E '^nod-ntfy_' || true); do
  m=$(vol "$v"); [ -n "$m" ] && tar --create --numeric-owner -C "$m" -f "$WORK/nod-volumes/$v.tar" .
done
SOURCES=(-C "$APP" data qdrant secrets .env docker-compose.yml)
for d in browser-perso-data pcbridge-data homeassistant-data printer-data; do [ -e "$APP/$d" ] && SOURCES+=(-C "$APP" "$d"); done
[ -f "$NOD/.env" ] && SOURCES+=(-C "$(dirname "$NOD")" self-host/.env self-host/compose.yaml)
NODNTFY="${NOD_NTFY_DIR:-/opt/nod-ntfy}"
[ -d "$NODNTFY" ] && SOURCES+=(-C "$(dirname "$NODNTFY")" nod-ntfy)
SOURCES+=(-C "$DEST" "$(basename "$WORK")")

KEY="$DEST/.cle-$STAMP"
openssl rand -out "$KEY" 32
set +e
tar --create --numeric-owner --warning=no-file-changed \
    --exclude='*/Cache' --exclude='*/Code Cache' --exclude='*/GPUCache' --exclude='*/DawnCache' \
    --exclude='*/CacheStorage' --exclude='*/ScriptCache' --exclude='*/component_crx_cache' \
    --exclude='*/optimization_guide_model_store' --exclude='*/GrShaderCache' --exclude='*/ShaderCache' \
    --exclude='*/SingletonLock' --exclude='*/SingletonSocket' --exclude='*/SingletonCookie' --exclude='*.sock' \
    --transform 's|^\.en-cours-[0-9-]*|nod-extra|' \
    "${SOURCES[@]}" \
  | zstd -q -T0 -10 \
  | openssl enc -aes-256-ctr -pbkdf2 -iter 100000 -salt -pass "file:$KEY" -out "$DEST/$STAMP.tar.zst.enc"
rc=("${PIPESTATUS[@]}")
set -e
# tar : 1 = un fichier a changé pendant la lecture (accepté) ; au-delà = erreur
[ "${rc[0]}" -le 1 ] && [ "${rc[1]}" = 0 ] && [ "${rc[2]}" = 0 ] || { echo "archive : codes ${rc[*]}" >&2; false; }
unpause_all
FROZEN=$(( $(date +%s) - START ))

openssl pkeyutl -encrypt -pubin -inkey "$PUB" -pkeyopt rsa_padding_mode:oaep -in "$KEY" -out "$DEST/$STAMP.key.enc"
shred -u "$KEY"
( cd "$DEST" && sha256sum "$STAMP.tar.zst.enc" "$STAMP.key.enc" > "$STAMP.sha256" )
chmod 600 "$DEST/$STAMP".*
chown root:root "$DEST/$STAMP".*
rm -rf "$WORK"

# 3) Rotation : garder les $KEEP dernières
ls -1 "$DEST"/*.tar.zst.enc 2>/dev/null | sort | head -n -"$KEEP" | while read -r old; do
  b="${old%.tar.zst.enc}"; rm -f "$b.tar.zst.enc" "$b.key.enc" "$b.sha256"
done

SIZE=$(du -h "$DEST/$STAMP.tar.zst.enc" | cut -f1)
TOTAL=$(( $(date +%s) - START ))
N=$(ls -1 "$DEST"/*.tar.zst.enc | wc -l)
logger -t homegofer-backup "OK $STAMP : $SIZE en ${TOTAL}s (services figés ${FROZEN}s), $N copies"
echo "OK $STAMP : $SIZE en ${TOTAL}s (services figés ${FROZEN}s), $N copies"
if [ "$(date +%u)" = 7 ] || [ "${1:-}" = "--notify" ]; then
  notify "Sauvegarde HomeGofer" "OK : $N copies chiffrées, la dernière $SIZE ($STAMP)." low
fi
