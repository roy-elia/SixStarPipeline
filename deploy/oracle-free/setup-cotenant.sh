#!/usr/bin/env bash
# Prepare a Six Star checkout on the VM that already runs the tennis pipeline.
#
#   git clone https://github.com/roy-elia/SixStarPipeline.git ~/SixStarPipeline
#   cd ~/SixStarPipeline && deploy/oracle-free/setup-cotenant.sh
#
# Runs as the service user, without sudo. It reuses what the tennis bootstrap
# already installed (Python 3.11, Node 22, ffmpeg, tesseract) and touches
# nothing outside this checkout: no apt, no Ollama, no swap, no systemd.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
TENNIS_UNIT="alcaraz-attack-pipeline.service"

if [[ $# -ne 0 ]]; then
  printf 'Usage: %s\n' "$0" >&2
  exit 2
fi
if [[ "$(id -u)" -eq 0 ]]; then
  printf 'Run as the service user, not root.\n' >&2
  exit 2
fi
if ! systemctl cat "$TENNIS_UNIT" >/dev/null 2>&1; then
  printf '%s is not installed here. On a fresh VM use bootstrap.sh instead.\n' \
    "$TENNIS_UNIT" >&2
  exit 2
fi
tennis_root="$(systemctl show -p WorkingDirectory --value "$TENNIS_UNIT")"
if [[ -z "$tennis_root" || "$tennis_root" == "$PROJECT_ROOT" ]]; then
  printf 'This is the tennis checkout. Clone Six Star into its own folder.\n' >&2
  exit 2
fi
for tool in python3.11 node npm ffmpeg ffprobe tesseract; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    printf '%s is missing. It should already be installed for tennis; stop and ask.\n' \
      "$tool" >&2
    exit 2
  fi
done

cd "$PROJECT_ROOT"
if [[ ! -x .venv/bin/python ]]; then
  python3.11 -m venv .venv
fi
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
npm --prefix watermark ci
.venv/bin/python manage_remotion_runtime.py sync

printf '\nSix Star checkout ready at %s.\n' "$PROJECT_ROOT"
printf 'Renders must share the tennis lock; put this line in .env:\n'
printf '  REMOTION_RENDER_LOCK_PATH=%s/watermark/.cache/render.lock\n' "$tennis_root"
