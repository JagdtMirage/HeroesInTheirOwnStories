#!/bin/sh
# Installs or updates the bot on Alpine. Run as root:
#   sh deploy/install-alpine.sh
# Safe to run again: .env, campaign.md and everything in data/ are kept.
set -eu

[ "$(id -u)" -eq 0 ] || { echo "Run this as root."; exit 1; }
SRC="$(cd "$(dirname "$0")/.." && pwd)"
APP=/opt/claude-dm
[ "$SRC" != "$APP" ] || { echo "Run this from the unpacked copy, not from $APP."; exit 1; }

apk add python3 ca-certificates tzdata nano

grep -q '^claudedm:' /etc/group || addgroup -S claudedm
id claudedm >/dev/null 2>&1 || adduser -S -D -H -h "$APP" -s /sbin/nologin -G claudedm claudedm

mkdir -p "$APP/campaign" "$APP/data"
chown claudedm:claudedm "$APP/data"
chmod 750 "$APP/data"
cp "$SRC"/*.py "$SRC/requirements.txt" "$APP/"
cp "$SRC/campaign/campaign.example.md" "$APP/campaign/"
# These may hold the user's edits: only fill them in when absent.
[ -e "$APP/campaign/dm_instructions.md" ] || cp "$SRC/campaign/dm_instructions.md" "$APP/campaign/"
[ -e "$APP/.env" ] || cp "$SRC/.env.example" "$APP/.env"
chown root:claudedm "$APP/.env"
chmod 640 "$APP/.env"

[ -x "$APP/.venv/bin/python" ] || python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install --quiet --no-cache-dir --only-binary :all: --require-hashes -r "$APP/requirements.txt"

cp "$SRC/deploy/claude-dm.openrc" /etc/init.d/claude-dm
chmod 755 /etc/init.d/claude-dm
rc-update add claude-dm default

if grep -Eq '^DISCORD_TOKEN=.+' "$APP/.env"; then
  rc-service claude-dm restart
  echo "Installed and started. Watch it with: tail -f /var/log/claude-dm.log"
else
  echo "Installed. Now fill in $APP/.env, then run: rc-service claude-dm start"
fi
