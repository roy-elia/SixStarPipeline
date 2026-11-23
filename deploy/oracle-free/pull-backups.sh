#!/usr/bin/env bash
set -euo pipefail

# Laptop side of the VM backup: copy the VM's encrypted archives off the VM and
# authenticate the newest one with the laptop's copy of the key. The archives
# are useless without the key, and the key never travels with them.
#
#   deploy/oracle-free/pull-backups.sh ubuntu@<vm-address>
if [[ $# -ne 1 ]]; then
  printf 'Usage: %s <ssh-target-of-the-vm>\n' "$0" >&2
  exit 2
fi
if [[ "$(uname -s)" != "Darwin" ]]; then
  printf 'Run this on the laptop, not on the VM.\n' >&2
  exit 2
fi
TARGET="$1"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
DEST="${ALCARAZ_VM_BACKUP_DIR:-$HOME/AlcarazBackups/vm}"
mkdir -p "$DEST"
chmod 0700 "$DEST"

rsync -a --ignore-existing --include='*.aapbackup' --exclude='*' \
  "$TARGET:AlcarazAttackPipeline/runs/backups/" "$DEST/"

newest="$(ls -1t "$DEST"/*.aapbackup 2>/dev/null | head -n 1 || true)"
if [[ -z "$newest" ]]; then
  printf 'No archive found on the VM yet.\n' >&2
  exit 1
fi
# Verify a copy so the receipt lands in a scratch directory, not beside the pull.
scratch="$(mktemp -d)"
trap 'rm -rf "$scratch"' EXIT
cp "$newest" "$scratch/"
"$PROJECT_ROOT/.venv/bin/python" "$PROJECT_ROOT/backup_private_state.py" \
  verify "$scratch/$(basename "$newest")"
