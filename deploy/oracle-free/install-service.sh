#!/usr/bin/env bash
set -euo pipefail

SERVICE_NAME="sixstar-pipeline.service"
# Six Star shares the VM with the tennis pipeline and must never replace,
# stop or reuse anything of its.
TENNIS_SERVICE_NAME="alcaraz-attack-pipeline.service"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
SERVICE_USER="${SUDO_USER:-}"
SERVICE_GROUP=""
SERVICE_HOME=""
CREDSTORE="/etc/credstore.encrypted/anthropic_api_key"
WITH_HARDENING=0

# This installer never enables or starts the unit. Enabling alone would start
# it on the next reboot, and the cloud copy must not run until the operator has
# confirmed the laptop is stopped and this VM is the recorded publisher.
if [[ $# -eq 1 && "$1" == "--with-hardening" ]]; then
  WITH_HARDENING=1
elif [[ $# -ne 0 ]]; then
  printf 'Usage: sudo %s [--with-hardening]\n' "$0" >&2
  exit 2
fi
if [[ "$(id -u)" -ne 0 ]]; then
  printf 'Run with sudo: sudo %s\n' "$0" >&2
  exit 2
fi
cd "$PROJECT_ROOT"
if [[ -z "$SERVICE_USER" || "$SERVICE_USER" == "root" ]]; then
  printf 'Run with sudo from the non-root account that will own the service.\n' >&2
  exit 2
fi
SERVICE_GROUP="$(id -gn "$SERVICE_USER")"
SERVICE_HOME="$(getent passwd "$SERVICE_USER" | cut -d: -f6)"
if [[ ! -x "$PROJECT_ROOT/.venv/bin/python" ]]; then
  printf 'Run bootstrap.sh before installing the service.\n' >&2
  exit 2
fi
if [[ ! -f "$PROJECT_ROOT/.env" || -L "$PROJECT_ROOT/.env" ]]; then
  printf '.env must be a regular file restored from the encrypted backup.\n' >&2
  exit 2
fi
if [[ "$(stat -c '%U' "$PROJECT_ROOT/.env")" != "$SERVICE_USER" ]]; then
  printf '.env must be owned by %s.\n' "$SERVICE_USER" >&2
  exit 2
fi
if [[ "$(stat -c '%a' "$PROJECT_ROOT/.env")" != "600" ]]; then
  printf '.env permissions must be exactly 0600.\n' >&2
  exit 2
fi
if systemctl is-active --quiet "$SERVICE_NAME"; then
  printf '%s is already running; refusing to replace its unit.\n' "$SERVICE_NAME" >&2
  exit 2
fi

as_service_user() {
  runuser -u "$SERVICE_USER" -- env HOME="$SERVICE_HOME" "$@"
}

if systemctl cat "$TENNIS_SERVICE_NAME" >/dev/null 2>&1; then
  tennis_root="$(systemctl show -p WorkingDirectory --value "$TENNIS_SERVICE_NAME")"
  if [[ -z "$tennis_root" || "$tennis_root" == "$PROJECT_ROOT" ]]; then
    printf 'This is the tennis checkout (%s). Install Six Star from its own clone.\n' \
      "$PROJECT_ROOT" >&2
    exit 2
  fi
  # Renders take turns with tennis through one lock file, so the two never
  # run Chromium at the same time on the shared cores.
  expected_lock="$tennis_root/watermark/.cache/render.lock"
  render_lock="$(as_service_user "$PROJECT_ROOT/.venv/bin/python" -c \
    'from config import get_settings; print(get_settings().remotion_render_lock_path)')"
  if [[ "$render_lock" != "$expected_lock" ]]; then
    printf 'Set REMOTION_RENDER_LOCK_PATH=%s in .env so renders take turns with tennis.\n' \
      "$expected_lock" >&2
    exit 2
  fi
fi

install -d -o "$SERVICE_USER" -g "$SERVICE_GROUP" -m 0700 \
  /var/tmp/sixstar-pipeline

# The restored publisher-host record names the laptop (released) until the
# operator claims this VM. Refuse before verification, because live preflight
# would otherwise claim a record that is missing because it was not restored.
if ! host_status="$(runuser -u "$SERVICE_USER" -- env \
  HOME="$SERVICE_HOME" \
  "$PROJECT_ROOT/.venv/bin/python" "$PROJECT_ROOT/manage_publisher_host.py" status)"; then
  printf 'No readable publisher-host record. Restore the backup written by\n' >&2
  printf '  manage_publisher_host.py handoff\n' >&2
  printf 'on the laptop, then run manage_publisher_host.py claim here.\n' >&2
  exit 2
fi
if ! printf '%s' "$host_status" | "$PROJECT_ROOT/.venv/bin/python" -c \
  'import json, sys; sys.exit(0 if json.load(sys.stdin).get("this_machine_publishes") is True else 1)'; then
  printf 'This VM is not the recorded publisher. After the laptop handoff, run\n' >&2
  printf '  .venv/bin/python manage_publisher_host.py claim\n' >&2
  exit 2
fi

# Which providers .env selects decides the unit's shape (Ollama dependency,
# local-vision pins, the encrypted credential). Only provider names are read.
needs="$(as_service_user "$PROJECT_ROOT/.venv/bin/python" "$SCRIPT_DIR/render_unit.py" needs)"
uses_anthropic="$(printf '%s' "$needs" | "$PROJECT_ROOT/.venv/bin/python" -c \
  'import json, sys; print("yes" if json.load(sys.stdin)["anthropic"] else "no")')"
if [[ "$uses_anthropic" == "yes" ]]; then
  # LoadCredentialEncrypted= fails the unit at start when the blob is missing,
  # so refuse here instead of installing a unit that cannot start.
  if [[ ! -f "$CREDSTORE" || -L "$CREDSTORE" ]]; then
    printf '.env selects a Claude provider but %s does not exist.\n' "$CREDSTORE" >&2
    printf 'Store the key first: .venv/bin/python manage_anthropic_key.py set\n' >&2
    exit 2
  fi
  if [[ "$(stat -c '%U:%G %a' "$CREDSTORE")" != "root:root 600" ]]; then
    printf '%s must be root:root with mode 0600.\n' "$CREDSTORE" >&2
    exit 2
  fi
fi

mapfile -t environment < <(as_service_user "$PROJECT_ROOT/.venv/bin/python" \
  "$SCRIPT_DIR/render_unit.py" environment --home "$SERVICE_HOME")
# Process substitution hides the renderer's exit status; an empty list means it failed.
if [[ ${#environment[@]} -eq 0 ]]; then
  printf 'Could not render the service environment.\n' >&2
  exit 2
fi
verify_command=("$PROJECT_ROOT/.venv/bin/python" "$PROJECT_ROOT/manage_launch_agent.py" \
  --label com.sixstar.pipeline.tiktok-to-youtube verify \
  --route tiktok_to_youtube --discovery-mode profiles \
  --accounts example_creator_v example_creator_w example_creator_x)
if [[ "$uses_anthropic" == "yes" ]]; then
  # Live preflight reads the key, which exists only inside a unit that loads it.
  "$SCRIPT_DIR/run-with-anthropic-key.sh" "${verify_command[@]}"
else
  runuser -u "$SERVICE_USER" -- env "${environment[@]}" "${verify_command[@]}"
fi

rendered="$(mktemp)"
trap 'rm -f "$rendered"' EXIT
as_service_user "$PROJECT_ROOT/.venv/bin/python" "$SCRIPT_DIR/render_unit.py" unit \
  --template "$SCRIPT_DIR/sixstar-pipeline.service.in" \
  --user "$SERVICE_USER" --group "$SERVICE_GROUP" --home "$SERVICE_HOME" > "$rendered"
install -m 0644 "$rendered" "/etc/systemd/system/$SERVICE_NAME"
if [[ "$WITH_HARDENING" -eq 1 ]]; then
  install -d -m 0755 "/etc/systemd/system/$SERVICE_NAME.d"
  install -m 0644 "$SCRIPT_DIR/sixstar-pipeline.hardening.conf" \
    "/etc/systemd/system/$SERVICE_NAME.d/hardening.conf"
fi
systemctl daemon-reload

printf '\nService installed, not enabled and not started.\n'
printf 'When the Six Star .env, YouTube token and Telegram bot are ready, run:\n'
printf '  sudo systemctl enable --now %s\n' "$SERVICE_NAME"
