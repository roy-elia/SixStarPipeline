#!/usr/bin/env bash
set -euo pipefail

SERVICE_NAME="alcaraz-weekly-digest.service"
TIMER_NAME="alcaraz-weekly-digest.timer"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
SERVICE_USER="${SUDO_USER:-}"

# Like install-service.sh, this installs and never enables. The digest reads
# the publishing machine's ledgers, so it belongs only where the pipeline runs,
# and the laptop's com.alcarazattack.digest.weekly must be unloaded first or
# both machines send one every Monday.
if [[ $# -ne 0 ]]; then
  printf 'Usage: sudo %s\n' "$0" >&2
  exit 2
fi
if [[ "$(id -u)" -ne 0 ]]; then
  printf 'Run with sudo: sudo %s\n' "$0" >&2
  exit 2
fi
if [[ -z "$SERVICE_USER" || "$SERVICE_USER" == "root" ]]; then
  printf 'Run with sudo from the non-root account that will own the service.\n' >&2
  exit 2
fi
SERVICE_GROUP="$(id -gn "$SERVICE_USER")"
SERVICE_HOME="$(getent passwd "$SERVICE_USER" | cut -d: -f6)"
cd "$PROJECT_ROOT"
if [[ ! -x "$PROJECT_ROOT/.venv/bin/python" ]]; then
  printf 'Run bootstrap.sh before installing the timer.\n' >&2
  exit 2
fi
if ! host_status="$(runuser -u "$SERVICE_USER" -- env \
  HOME="$SERVICE_HOME" \
  "$PROJECT_ROOT/.venv/bin/python" "$PROJECT_ROOT/manage_publisher_host.py" status)" \
  || ! printf '%s' "$host_status" | "$PROJECT_ROOT/.venv/bin/python" -c \
    'import json, sys; sys.exit(0 if json.load(sys.stdin).get("this_machine_publishes") is True else 1)'; then
  printf 'This VM is not the recorded publisher; the digest would report the\n' >&2
  printf 'wrong machine'"'"'s ledgers. Claim it first.\n' >&2
  exit 2
fi

escape_sed_replacement() {
  printf '%s' "$1" | sed 's/[&|\\]/\\&/g'
}

sed \
  -e "s|@@PROJECT_ROOT@@|$(escape_sed_replacement "$PROJECT_ROOT")|g" \
  -e "s|@@SERVICE_USER@@|$(escape_sed_replacement "$SERVICE_USER")|g" \
  -e "s|@@SERVICE_GROUP@@|$(escape_sed_replacement "$SERVICE_GROUP")|g" \
  -e "s|@@SERVICE_HOME@@|$(escape_sed_replacement "$SERVICE_HOME")|g" \
  "$SCRIPT_DIR/alcaraz-weekly-digest.service.in" \
  > "/etc/systemd/system/$SERVICE_NAME"
install -m 0644 "$SCRIPT_DIR/$TIMER_NAME" "/etc/systemd/system/$TIMER_NAME"
chmod 0644 "/etc/systemd/system/$SERVICE_NAME"
systemctl daemon-reload

printf '\nDigest timer installed, not enabled.\n'
printf 'Unload the laptop'"'"'s com.alcarazattack.digest.weekly, then run:\n'
printf '  sudo systemctl enable --now %s\n' "$TIMER_NAME"
