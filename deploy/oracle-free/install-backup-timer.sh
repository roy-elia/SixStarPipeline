#!/usr/bin/env bash
set -euo pipefail

SERVICE_NAME="sixstar-state-backup.service"
TIMER_NAME="sixstar-state-backup.timer"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
SERVICE_USER="${SUDO_USER:-}"

# Installs and never enables, like the other installers. The archives live in
# runs/backups on this VM; the key lives outside the project tree so a copy of
# the project never carries both. Pull archives off the VM with
# pull-backups.sh on the laptop.
if [[ $# -ne 0 ]]; then
  printf 'Usage: sudo %s\n' "$0" >&2
  exit 2
fi
if [[ "$(uname -s)" != "Linux" ]]; then
  printf 'This installer is for the Linux VM only.\n' >&2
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
# Six Star encrypts with the same key as tennis, so the copy the owner already
# keeps off the VM can open either channel's archives.
KEY_FILE="$SERVICE_HOME/.config/alcaraz-attack-pipeline/private-backup.key"
cd "$PROJECT_ROOT"
if [[ ! -x "$PROJECT_ROOT/.venv/bin/python" ]]; then
  printf 'Run bootstrap.sh before installing the timer.\n' >&2
  exit 2
fi
if [[ ! -f "$KEY_FILE" ]]; then
  printf 'No backup key at %s.\n' "$KEY_FILE" >&2
  printf 'Copy the laptop key there (mode 0600) so either machine can verify\n' >&2
  printf 'the other'"'"'s archives, then rerun.\n' >&2
  exit 2
fi
key_mode="$(stat -c '%a' "$KEY_FILE")"
key_owner="$(stat -c '%U' "$KEY_FILE")"
if [[ "$key_mode" != "600" && "$key_mode" != "400" ]] || [[ "$key_owner" != "$SERVICE_USER" ]]; then
  printf 'Backup key must be owned by %s with mode 0600 or 0400 (is %s, %s).\n' \
    "$SERVICE_USER" "$key_owner" "$key_mode" >&2
  exit 2
fi
case "$KEY_FILE" in
  "$PROJECT_ROOT"/*)
    printf 'Backup key must not live inside the project tree.\n' >&2
    exit 2
    ;;
esac
if ! host_status="$(runuser -u "$SERVICE_USER" -- env \
  HOME="$SERVICE_HOME" \
  "$PROJECT_ROOT/.venv/bin/python" "$PROJECT_ROOT/manage_publisher_host.py" status)" \
  || ! printf '%s' "$host_status" | "$PROJECT_ROOT/.venv/bin/python" -c \
    'import json, sys; sys.exit(0 if json.load(sys.stdin).get("this_machine_publishes") is True else 1)'; then
  printf 'This VM is not the recorded publisher; its state is not the one to back up.\n' >&2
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
  -e "s|@@KEY_FILE@@|$(escape_sed_replacement "$KEY_FILE")|g" \
  "$SCRIPT_DIR/sixstar-state-backup.service.in" \
  > "/etc/systemd/system/$SERVICE_NAME"
install -m 0644 "$SCRIPT_DIR/$TIMER_NAME" "/etc/systemd/system/$TIMER_NAME"
chmod 0644 "/etc/systemd/system/$SERVICE_NAME"
systemctl daemon-reload

printf '\nBackup timer installed, not enabled. Outside 23:00-12:00 Toronto, run:\n'
printf '  sudo systemctl start %s   # one backup now, then check its journal\n' "$SERVICE_NAME"
printf '  sudo systemctl enable --now %s\n' "$TIMER_NAME"
