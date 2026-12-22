# Backup and restore

`scripts/backup.sh` makes an encrypted backup of HomeGofer, and of Nod if it is installed on the same server. The commands
below use its default paths. Replace `<server>` with your server's address and `YYYYMMDD-HHMM` with the name of a backup.

## Set it up

1. On your own computer, create the key pair:

   ```bash
   mkdir -p ~/.homegofer && chmod 700 ~/.homegofer
   openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:4096 -out ~/.homegofer/backup-private.pem
   openssl pkey -in ~/.homegofer/backup-private.pem -pubout -out ~/.homegofer/backup.pub.pem
   ssh root@<server> 'mkdir -p /etc/homegofer'
   scp ~/.homegofer/backup.pub.pem root@<server>:/etc/homegofer/backup.pub.pem
   ```

   The private key must never be on the server. **Keep a copy in your password manager:** without it, the backups cannot be read.
2. On the server, run it every night as root, for example in `/etc/cron.d/homegofer-backup`:

   ```
   0 4 * * * root /opt/homegofer/scripts/backup.sh
   ```

The script needs `zstd` and `openssl`. Settings are environment variables: `HOMEGOFER_DIR` (the folder that contains `data/`
and `qdrant/`), `BACKUP_DIR`, `BACKUP_PUBKEY`, `NOD_DIR`, `NOD_NTFY_DIR`. To keep more than 7 copies, change `KEEP` in the script.

## What is saved

`data/`, `qdrant/`, `secrets/`, `.env`, `docker-compose.yml`, `browser-perso-data/` (without caches), `pcbridge-data/`,
`homeassistant-data/`, `printer-data/`, and for Nod its settings, database dump and volumes.

Containers are paused during the copy so that files are consistent. Each backup in `/var/backups/homegofer/` has three files:

- `….tar.zst.enc`: the archive, compressed then encrypted with AES-256
- `….key.enc`: that archive's AES key, encrypted with your public key
- `….sha256`: checksums

ntfy alerts you when a backup fails, and sends a short message on Sundays when all is well.

## Restore

Run these from your own computer. The private key goes through SSH and is not written to the server's disk.

### 1. Choose and check a backup

```bash
ssh root@<server> 'cd /var/backups/homegofer && ls -1 *.tar.zst.enc && sha256sum -c YYYYMMDD-HHMM.sha256'
```

### 2. Decrypt it into a temporary folder

Nothing is overwritten.

```bash
ssh root@<server> 'set -e; S=YYYYMMDD-HHMM; B=/var/backups/homegofer
  T=/opt/restore-$S; mkdir -m 700 "$T"
  openssl pkeyutl -decrypt -inkey /dev/stdin -pkeyopt rsa_padding_mode:oaep -in "$B/$S.key.enc" -out "$T/.key"
  openssl enc -d -aes-256-ctr -pbkdf2 -iter 100000 -pass "file:$T/.key" -in "$B/$S.tar.zst.enc" | zstd -dq | tar -x -C "$T"
  shred -u "$T/.key"; ls -la "$T"' < ~/.homegofer/backup-private.pem
```

### 3. Put HomeGofer back

The current state is moved aside, not deleted. To restore only some items, shorten the list in the loop.

```bash
ssh root@<server> 'set -e; S=YYYYMMDD-HHMM; T=/opt/restore-$S; A=/opt/homegofer; O=/opt/homegofer-before-$S
  cd "$A" && docker compose stop
  mkdir -p "$O"
  for d in data qdrant secrets browser-perso-data pcbridge-data homeassistant-data printer-data .env; do
    if [ -e "$T/$d" ]; then
      if [ -e "$A/$d" ]; then mv "$A/$d" "$O/"; fi
      cp -a "$T/$d" "$A/"
    fi
  done
  docker compose up -d'
```

### 4. Put Nod back, if you use it

```bash
ssh root@<server> 'set -e; S=YYYYMMDD-HHMM; T=/opt/restore-$S
  cd /opt/nod/deployment/self-host
  # The dump replaces the existing tables
  zstd -dc "$T/nod-extra/nod-postgres.sql.zst" | docker exec -i nod-postgres-1 psql -U nod -d nod
  # One volume, for example server-data
  docker compose stop
  M=$(docker volume inspect -f "{{.Mountpoint}}" nod_server-data)
  tar -x -C "$M" -f "$T/nod-extra/nod-volumes/nod_server-data.tar"
  docker compose up -d'
```

### 5. Clean up

The temporary folder contains secrets in clear text. Delete it once everything works:

```bash
ssh root@<server> 'rm -rf /opt/restore-YYYYMMDD-HHMM'
```
