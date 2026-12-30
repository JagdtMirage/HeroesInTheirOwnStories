#!/bin/bash
# Installs or updates the bot on a Debian 13 or Ubuntu 24.04+ container or VM. Run as root:
#   bash deploy/install.sh
# Safe to run again: .env, campaign.md and everything in data/ are kept.
set -euo pipefail

[ "$(id -u)" -eq 0 ] || { echo "Run this as root."; exit 1; }
SRC="$(cd "$(dirname "$0")/.." && pwd)"
APP=/opt/claude-dm
[ "$SRC" != "$APP" ] || { echo "Run this from the unpacked copy, not from $APP."; exit 1; }

apt-get update -qq
if ! apt-cache show python3-venv >/dev/null 2>&1; then
  echo "python3-venv isn't available. On Ubuntu, enable the 'universe' repository, then run this again."
  exit 1
fi
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 python3-venv ca-certificates tzdata nano

id claudedm >/dev/null 2>&1 || useradd --system --home-dir "$APP" --shell /usr/sbin/nologin claudedm

install -d -m 755 "$APP" "$APP/campaign"
install -d -m 750 -o claudedm -g claudedm "$APP/data"
install -m 644 "$SRC"/*.py "$SRC/requirements.txt" "$APP/"
install -m 644 "$SRC/campaign/campaign.example.md" "$APP/campaign/"
# These may hold the user's edits: only fill them in when absent.
[ -e "$APP/campaign/dm_instructions.md" ] || install -m 644 "$SRC/campaign/dm_instructions.md" "$APP/campaign/"
[ -e "$APP/.env" ] || install -m 640 -g claudedm "$SRC/.env.example" "$APP/.env"

[ -x "$APP/.venv/bin/python" ] || python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install --quiet --require-hashes -r "$APP/requirements.txt"

install -m 644 "$SRC/deploy/claude-dm.service" /etc/systemd/system/claude-dm.service
systemctl daemon-reload
systemctl enable --quiet claude-dm

if grep -Eq '^DISCORD_TOKEN=.+' "$APP/.env"; then
  systemctl restart claude-dm
  echo "Installed and started. Watch it with: journalctl -u claude-dm -f"
else
  echo "Installed. Now fill in $APP/.env, then run: systemctl restart claude-dm"
fi
