#!/usr/bin/env bash
# Run one command as the service user with the Anthropic credential loaded the
# same way alcaraz-attack-pipeline.service loads it: systemd decrypts the blob
# into a private $CREDENTIALS_DIRECTORY for a transient unit. The key never
# passes through this shell, argv, the environment or a file you can read.
#
#   sudo deploy/oracle-free/run-with-anthropic-key.sh .venv/bin/python replay_vision.py ...
#   sudo deploy/oracle-free/run-with-anthropic-key.sh .venv/bin/python manage_anthropic_key.py status
#
# Relative commands resolve against the project root first, then PATH.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
CREDSTORE="/etc/credstore.encrypted/anthropic_api_key"
SERVICE_USER="${SUDO_USER:-}"

if [[ $# -lt 1 ]]; then
  printf 'Usage: sudo %s COMMAND [ARGS...]\n' "$0" >&2
  exit 2
fi
if [[ "$(id -u)" -ne 0 ]]; then
  printf 'Run with sudo from the account that owns the service.\n' >&2
  exit 2
fi
if [[ -z "$SERVICE_USER" || "$SERVICE_USER" == "root" ]]; then
  printf 'Run with sudo from the non-root account that owns the service.\n' >&2
  exit 2
fi
if [[ ! -f "$CREDSTORE" || -L "$CREDSTORE" ]]; then
  printf 'No encrypted Anthropic credential at %s.\n' "$CREDSTORE" >&2
  printf 'Store one with: .venv/bin/python manage_anthropic_key.py set\n' >&2
  exit 2
fi
if [[ "$(stat -c '%U:%G %a' "$CREDSTORE")" != "root:root 600" ]]; then
  printf '%s must be root:root with mode 0600.\n' "$CREDSTORE" >&2
  exit 2
fi
cd "$PROJECT_ROOT"
SERVICE_GROUP="$(id -gn "$SERVICE_USER")"
SERVICE_HOME="$(getent passwd "$SERVICE_USER" | cut -d: -f6)"

command_path="$1"
shift
if [[ "$command_path" != /* ]]; then
  if [[ -x "$PROJECT_ROOT/$command_path" ]]; then
    command_path="$PROJECT_ROOT/$command_path"
  else
    command_path="$(command -v "$command_path")"
  fi
fi

# The same Environment= pairs the unit gets, rendered from the same code.
mapfile -t environment < <(runuser -u "$SERVICE_USER" -- env HOME="$SERVICE_HOME" \
  "$PROJECT_ROOT/.venv/bin/python" "$SCRIPT_DIR/render_unit.py" environment \
  --home "$SERVICE_HOME")
# Process substitution hides the renderer's exit status; an empty list means it failed.
if [[ ${#environment[@]} -eq 0 ]]; then
  printf 'Could not render the service environment.\n' >&2
  exit 2
fi
setenv=()
for pair in "${environment[@]}"; do
  setenv+=("--setenv=$pair")
done

exec systemd-run --quiet --pipe --wait --collect --service-type=exec \
  --uid="$SERVICE_USER" --gid="$SERVICE_GROUP" \
  --working-directory="$PROJECT_ROOT" \
  -p UMask=0077 -p NoNewPrivileges=yes \
  -p "LoadCredentialEncrypted=anthropic_api_key:$CREDSTORE" \
  "${setenv[@]}" -- "$command_path" "$@"
