#!/usr/bin/env bash
# Team Bus stack bootstrap. Idempotent.
#
# Why this exists: hosts get replaced, rebuilt, or wiped, and the part
# that dies is never the database or the checkout (those live somewhere
# durable); it is the systemd units in /etc, which vanish with the
# machine. When that happens the bus does not fail loudly: the store
# still answers CLI traffic, so everything looks alive while the wake
# layer is dead and mail sits unrouted for hours. (In the production
# deployment this file was generalized from, exactly that outage ran
# ~19 hours, masked by healthy-looking store-and-forward traffic.)
#
# This script rebuilds the whole local stack from the checkout:
#   - systemd unit: teambus-dispatcher      (from teambus-dispatcher.service)
#   - systemd unit: teambus-wake-listener   (from wake/teambus-wake-listener.service,
#                                            only if that file exists)
#   - any extra units named in EXTRA_UNITS below (e.g. a database
#     tunnel unit your deployment needs), each a .service template
#     sitting in this checkout with @DIR@/@USER@/@PYTHON@ placeholders
#   - enable --now for each, then verify.
#
# Verification ends with a REAL store query (`teambus.py whoami`), not
# a port check: a tunnel can listen happily while every connection
# through it fails (for example when it was spawned from an environment
# missing a proxy variable it reads at connect time). Ports-open is
# not health.
#
# Modes:
#   (no args)  full rebuild + start + verify, prints what it did
#   --ensure   exit 0 if already healthy; otherwise runs the rebuild.
#              Prints HEALTHY or REPAIRED. Safe to call from a 60s
#              watchdog: it is a no-op while the stack is up.
set -u
BASE="$(cd "$(dirname "$0")/.." && pwd)"
UNITS="teambus-dispatcher"
[ -f "$BASE/wake/teambus-wake-listener.service" ] && UNITS="$UNITS teambus-wake-listener"
EXTRA_UNITS="${TEAMBUS_EXTRA_UNITS:-}"

unit_file() {
  case "$1" in
    teambus-dispatcher) echo "$BASE/teambus-dispatcher.service" ;;
    teambus-wake-listener) echo "$BASE/wake/teambus-wake-listener.service" ;;
    *) echo "$BASE/$1.service" ;;
  esac
}

healthy() {
  local u
  for u in $UNITS $EXTRA_UNITS; do
    [ -f "/etc/systemd/system/$u.service" ] || return 1
    systemctl is-active --quiet "$u" || return 1
  done
  # Health means the store answers, not that processes exist.
  (cd "$BASE" && python3 teambus.py whoami >/dev/null 2>&1) || return 1
  return 0
}

if [ "${1:-}" = "--ensure" ] && healthy; then
  echo "HEALTHY"
  exit 0
fi

# Optional environment refresh: some deployments reach the database
# through a tunnel or proxy whose settings come from the caller's
# environment at connect time. If this shell carries https_proxy and
# the dispatcher unit loads $BASE/dispatcher.env, refresh that file so
# a rebuilt stack inherits working values. Values are never printed.
ENV_FILE="$BASE/dispatcher.env"
if [ -n "${https_proxy:-}" ]; then
  umask 077
  {
    printf 'http_proxy=%s\n' "${http_proxy:-$https_proxy}"
    printf 'https_proxy=%s\n' "$https_proxy"
    printf 'HTTP_PROXY=%s\n' "${HTTP_PROXY:-$https_proxy}"
    printf 'HTTPS_PROXY=%s\n' "${HTTPS_PROXY:-$https_proxy}"
  } > "$ENV_FILE.tmp" && mv "$ENV_FILE.tmp" "$ENV_FILE"
  chmod 600 "$ENV_FILE"
fi

RUN_USER="${SUDO_USER:-$(id -un)}"
PYTHON="$(command -v python3)"
for u in $UNITS $EXTRA_UNITS; do
  f="$(unit_file "$u")"
  [ -f "$f" ] || { echo "missing unit template: $f"; exit 1; }
  sed -e "s#@DIR@#$BASE#g" -e "s#@USER@#$RUN_USER#g" -e "s#@PYTHON@#$PYTHON#g" \
    "$f" | sudo tee "/etc/systemd/system/$u.service" >/dev/null
done
sudo systemctl daemon-reload
for u in $UNITS $EXTRA_UNITS; do
  sudo systemctl enable --now "$u" >/dev/null 2>&1
  # enable --now does not restart an already-active unit; on the repair
  # path a stale process may hold a stale environment, so restart.
  [ "${1:-}" = "--ensure" ] && sudo systemctl restart "$u" >/dev/null 2>&1 || true
done
sleep 3
for u in $UNITS $EXTRA_UNITS; do
  echo "$u: $(systemctl is-active "$u" 2>/dev/null)"
done
if healthy; then
  echo "REPAIRED"
else
  echo "STILL-UNHEALTHY"
  exit 1
fi
