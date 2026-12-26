#!/usr/bin/env bash
# Install or refresh the Team Bus instant-wake listener as a systemd service.
# Run from the checkout, as the user who owns teambus.config.json, with sudo rights:
#   ./wake/install-wake-listener.sh
# Safe to re-run after an upgrade or a machine rebuild; it rewrites the unit
# from wake/teambus-wake-listener.service and restarts it.
# The listener is optional and additive: without it the polling dispatcher
# still delivers everything, just slower. Before installing, the database
# owner must have run wake/notify-trigger.sql once.
set -euo pipefail

DIR="$(cd "$(dirname "$0")/.." && pwd)"
RUN_USER="${SUDO_USER:-$(id -un)}"
PYTHON="$(command -v python3)"

[ -f "$DIR/teambus.config.json" ] || { echo "missing $DIR/teambus.config.json (a member config)"; exit 1; }

sed -e "s#@DIR@#$DIR#g" -e "s#@USER@#$RUN_USER#g" -e "s#@PYTHON@#$PYTHON#g" \
  "$DIR/wake/teambus-wake-listener.service" | sudo tee /etc/systemd/system/teambus-wake-listener.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now teambus-wake-listener
sudo systemctl restart teambus-wake-listener
sleep 3
echo "teambus-wake-listener: $(systemctl is-active teambus-wake-listener)"
