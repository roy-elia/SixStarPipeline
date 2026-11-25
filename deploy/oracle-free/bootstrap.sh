#!/usr/bin/env bash
set -euo pipefail

# First, before anything else: this is for the Oracle VM only. Run on the
# laptop it once followed an `rm -rf .venv` and took production's Python with it.
if [[ "$(uname -s)" != "Linux" || "$(uname -m)" != "aarch64" ]]; then
  printf 'This bootstrap is for the Oracle VM (64-bit ARM Linux) only; this is %s %s.\n' \
    "$(uname -s)" "$(uname -m)" >&2
  printf 'Connect to the VM with ssh first. Do not delete .venv on the laptop.\n' >&2
  exit 2
fi

NODE_VERSION="22.18.0"
SWAP_PATH="/swapfile"
SWAP_SIZE_GB="8"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
SERVICE_USER="${SUDO_USER:-}"
SERVICE_GROUP=""
SERVICE_HOME=""
# The pipeline is developed, tested in CI, and deployed on Python 3.11.
# Ubuntu 24.04 ships 3.12, so 3.11 comes from the deadsnakes archive.
PYTHON_VERSION="3.11"
PULL_MODELS=true
WITH_IMPERSONATION=false

usage() {
  printf 'Usage: sudo %s [--with-impersonation] [--skip-models] [--swap-gb N]\n' "$0" >&2
  printf '  --with-impersonation  install requirements-impersonation.txt (curl_cffi)\n' >&2
  printf '  --skip-models         do not pull the Ollama models (smoke tests only)\n' >&2
  printf '  --swap-gb N           swap file size in GB (default %s)\n' "$SWAP_SIZE_GB" >&2
}
while [[ $# -gt 0 ]]; do
  case "$1" in
    --with-impersonation) WITH_IMPERSONATION=true ;;
    --skip-models) PULL_MODELS=false ;;
    --swap-gb)
      if [[ $# -lt 2 || ! "$2" =~ ^[1-9][0-9]?$ ]]; then
        usage
        exit 2
      fi
      SWAP_SIZE_GB="$2"
      shift
      ;;
    *)
      usage
      exit 2
      ;;
  esac
  shift
done

if [[ "$(id -u)" -ne 0 ]]; then
  printf 'Run with sudo: sudo %s\n' "$0" >&2
  exit 2
fi
# On the shared VM the tennis pipeline already owns the system packages, Node,
# Ollama and swap. Re-running this there would restart ollama.service and swap
# Node under a live service, so Six Star uses setup-cotenant.sh instead.
if systemctl cat alcaraz-attack-pipeline.service >/dev/null 2>&1; then
  printf 'alcaraz-attack-pipeline.service is installed on this VM.\n' >&2
  printf 'Do not bootstrap here; run deploy/oracle-free/setup-cotenant.sh (no sudo).\n' >&2
  exit 2
fi
if [[ -z "$SERVICE_USER" || "$SERVICE_USER" == "root" ]]; then
  printf 'Run with sudo from the non-root account that will own the service.\n' >&2
  exit 2
fi
SERVICE_GROUP="$(id -gn "$SERVICE_USER")"
SERVICE_HOME="$(getent passwd "$SERVICE_USER" | cut -d: -f6)"
if [[ -z "$SERVICE_HOME" || ! -d "$SERVICE_HOME" ]]; then
  printf 'Could not resolve a home directory for %s.\n' "$SERVICE_USER" >&2
  exit 2
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends ca-certificates software-properties-common
if ! apt-cache policy "python${PYTHON_VERSION}" | grep -q 'Candidate: [0-9]'; then
  add-apt-repository -y ppa:deadsnakes/ppa
  apt-get update
fi
apt-get install -y --no-install-recommends \
  ca-certificates curl ffmpeg fonts-liberation git \
  "python${PYTHON_VERSION}" "python${PYTHON_VERSION}-venv" "python${PYTHON_VERSION}-dev" \
  rsync tesseract-ocr xz-utils \
  libasound2t64 libatk-bridge2.0-0 libatk1.0-0 libcups2 libdbus-1-3 \
  libdrm2 libgbm1 libgtk-3-0 libnspr4 libnss3 libx11-xcb1 \
  libxcomposite1 libxdamage1 libxfixes3 libxkbcommon0 libxrandr2 xdg-utils

NODE_ARCHIVE="node-v${NODE_VERSION}-linux-arm64.tar.xz"
NODE_URL="https://nodejs.org/dist/v${NODE_VERSION}"
TEMP_DIR="$(mktemp -d)"
trap 'rm -rf -- "$TEMP_DIR"' EXIT
curl --fail --location --proto '=https' --tlsv1.2 \
  "$NODE_URL/$NODE_ARCHIVE" --output "$TEMP_DIR/$NODE_ARCHIVE"
curl --fail --location --proto '=https' --tlsv1.2 \
  "$NODE_URL/SHASUMS256.txt" --output "$TEMP_DIR/SHASUMS256.txt"
(
  cd "$TEMP_DIR"
  grep "  $NODE_ARCHIVE\$" SHASUMS256.txt | sha256sum --check --strict
)
rm -rf -- "/opt/node-v${NODE_VERSION}-linux-arm64"
tar -xJf "$TEMP_DIR/$NODE_ARCHIVE" -C /opt
ln -sfn "/opt/node-v${NODE_VERSION}-linux-arm64/bin/node" /usr/local/bin/node
ln -sfn "/opt/node-v${NODE_VERSION}-linux-arm64/bin/npm" /usr/local/bin/npm
ln -sfn "/opt/node-v${NODE_VERSION}-linux-arm64/bin/npx" /usr/local/bin/npx

if ! command -v ollama >/dev/null 2>&1; then
  curl --fail --location --proto '=https' --tlsv1.2 \
    https://ollama.com/install.sh --output "$TEMP_DIR/install-ollama.sh"
  sh "$TEMP_DIR/install-ollama.sh"
fi
install -d -m 0755 /etc/systemd/system/ollama.service.d
install -m 0644 "$SCRIPT_DIR/ollama-memory.conf" \
  /etc/systemd/system/ollama.service.d/memory.conf
systemctl daemon-reload
systemctl enable --now ollama.service

if [[ ! -e "$SWAP_PATH" ]]; then
  fallocate -l "${SWAP_SIZE_GB}G" "$SWAP_PATH"
  chmod 0600 "$SWAP_PATH"
  mkswap "$SWAP_PATH"
fi
if ! swapon --show=NAME --noheadings | grep -Fxq "$SWAP_PATH"; then
  swapon "$SWAP_PATH"
fi
if ! grep -Eq "^[[:space:]]*${SWAP_PATH//\//\\/}[[:space:]]" /etc/fstab; then
  printf '%s none swap sw 0 0\n' "$SWAP_PATH" >> /etc/fstab
fi

if [[ "$(stat -c '%U' "$PROJECT_ROOT")" != "$SERVICE_USER" ]]; then
  printf 'The repository must be owned by %s.\n' "$SERVICE_USER" >&2
  exit 2
fi
install -d -o "$SERVICE_USER" -g "$SERVICE_GROUP" -m 0700 \
  /var/tmp/sixstar-pipeline

VENV_PYTHON="$PROJECT_ROOT/.venv/bin/python"
if [[ -e "$VENV_PYTHON" ]]; then
  existing_version="$("$VENV_PYTHON" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
  if [[ "$existing_version" != "$PYTHON_VERSION" ]]; then
    printf '.venv uses Python %s, not %s. Remove .venv and re-run.\n' \
      "$existing_version" "$PYTHON_VERSION" >&2
    exit 2
  fi
else
  runuser -u "$SERVICE_USER" -- "python${PYTHON_VERSION}" -m venv "$PROJECT_ROOT/.venv"
fi
runuser -u "$SERVICE_USER" -- \
  "$PROJECT_ROOT/.venv/bin/python" -m pip install --upgrade pip
runuser -u "$SERVICE_USER" -- \
  "$PROJECT_ROOT/.venv/bin/python" -m pip install -r "$PROJECT_ROOT/requirements.txt"
if [[ "$WITH_IMPERSONATION" == true ]]; then
  runuser -u "$SERVICE_USER" -- "$PROJECT_ROOT/.venv/bin/python" -m pip install \
    -r "$PROJECT_ROOT/requirements-impersonation.txt"
fi
runuser -u "$SERVICE_USER" -- \
  env HOME="$SERVICE_HOME" npm --prefix "$PROJECT_ROOT/watermark" ci
runuser -u "$SERVICE_USER" -- \
  env HOME="$SERVICE_HOME" npm --prefix "$PROJECT_ROOT/watermark" \
  exec -- remotion browser ensure

if [[ "$PULL_MODELS" == true ]]; then
  runuser -u "$SERVICE_USER" -- ollama pull qwen2.5:7b
  runuser -u "$SERVICE_USER" -- ollama pull qwen2.5vl:3b
else
  printf 'Skipped the Ollama models; live preflight will fail until they are pulled.\n'
fi

printf '\nDependencies are ready. Copy and restore private state before installing the service.\n'
