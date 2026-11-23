#!/usr/bin/env bash
set -euo pipefail

SERVICE_NAME="alcaraz-performance-review.service"
CREDSTORE="/etc/credstore.encrypted/anthropic_api_key"
TIMER_NAME="alcaraz-performance-review.timer"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
SERVICE_USER="${SUDO_USER:-}"

# Like install-service.sh, this installs and never enables. The review reads
# the publishing machine's ledgers and spends Claude credit, so it belongs only
# where the pipeline runs.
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
  printf 'This VM is not the recorded publisher; the review would read the\n' >&2
  printf 'wrong machine'"'"'s ledgers. Claim it first.\n' >&2
  exit 2
fi

# LoadCredentialEncrypted= fails the unit at start when the blob is missing.
if [[ ! -f "$CREDSTORE" || -L "$CREDSTORE" \
  || "$(stat -c '%U:%G %a' "$CREDSTORE")" != "root:root 600" ]]; then
  printf '%s must exist as root:root mode 0600 (manage_anthropic_key.py set).\n' "$CREDSTORE" >&2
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
  "$SCRIPT_DIR/alcaraz-performance-review.service.in" \
  > "/etc/systemd/system/$SERVICE_NAME"
install -m 0644 "$SCRIPT_DIR/$TIMER_NAME" "/etc/systemd/system/$TIMER_NAME"
chmod 0644 "/etc/systemd/system/$SERVICE_NAME"
systemctl daemon-reload

printf '\nPerformance review timer installed, not enabled.\n'
printf 'Needs PERFORMANCE_REVIEW_ENABLED=true in .env. To enable:\n'
printf '  sudo systemctl enable --now %s\n' "$TIMER_NAME"
