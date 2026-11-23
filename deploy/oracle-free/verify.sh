#!/usr/bin/env bash
# Read-only checks for the Oracle VM. Run as the service user from the
# repository. Prints one PASS or FAIL line per check; exits non-zero on any FAIL.
#
#   deploy/oracle-free/verify.sh [TIKTOK_VIDEO_URL]
#
# TikTok is contacted only when a URL is given, and then only for one
# `yt_dlp --simulate` probe. Nothing is installed, written or started.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
PYTHON="$PROJECT_ROOT/.venv/bin/python"
PROBE_URL="${1:-}"
FAILURES=0
UNIT="alcaraz-attack-pipeline.service"
CREDSTORE="/etc/credstore.encrypted/anthropic_api_key"
CREDENTIAL_LINE="LoadCredentialEncrypted=anthropic_api_key:$CREDSTORE"

if [[ $# -gt 1 ]]; then
  printf 'Usage: %s [TIKTOK_VIDEO_URL]\n' "$0" >&2
  exit 2
fi
if [[ "$(id -u)" -eq 0 ]]; then
  printf 'Run as the service user, not root.\n' >&2
  exit 2
fi
cd "$PROJECT_ROOT" || exit 2

check() {
  local name="$1"
  shift
  if "$@" >/dev/null 2>&1; then
    printf 'PASS  %s\n' "$name"
  else
    printf 'FAIL  %s\n' "$name"
    FAILURES=$((FAILURES + 1))
  fi
}

python_is_311() {
  "$PYTHON" -c 'import sys; sys.exit(0 if sys.version_info[:2] == (3, 11) else 1)'
}
node_is_22() {
  [[ "$(node -p 'process.versions.node.split(".")[0]')" == "22" ]]
}
ollama_has_models() {
  local models
  models="$(ollama list)" || return 1
  grep -q '^qwen2.5:7b' <<<"$models" && grep -q '^qwen2.5vl:3b' <<<"$models"
}
impersonation_enabled() {
  [[ "$(grep -E '^TIKTOK_DOWNLOAD_IMPERSONATION_ENABLED=' .env 2>/dev/null \
    | tail -n 1 | cut -d= -f2 | tr '[:upper:]' '[:lower:]')" == "true" ]]
}
impersonation_targets_listed() {
  "$PYTHON" -m yt_dlp --ignore-config --list-impersonate-targets 2>&1 | grep -qi 'chrome'
}
host_is_publisher() {
  "$PYTHON" manage_publisher_host.py status | "$PYTHON" -c \
    'import json, sys; sys.exit(0 if json.load(sys.stdin).get("this_machine_publishes") is True else 1)'
}
needs() {
  "$PYTHON" "$SCRIPT_DIR/render_unit.py" needs | "$PYTHON" -c \
    "import json, sys; sys.exit(0 if json.load(sys.stdin)['$1'] else 1)"
}
preflight_passes() {
  local command=("$PYTHON" run_pipeline.py \
    --route tiktok_to_youtube --discovery-mode profiles \
    --accounts example_creator_a example_creator_c --backup-accounts example_creator_e --preflight-only)
  if needs anthropic; then
    # The key exists only inside a unit that loads the credential.
    sudo -n "$SCRIPT_DIR/run-with-anthropic-key.sh" "${command[@]}"
  else
    SOURCE_CREATOR_TEXT_OCR_ENGINE=tesseract "${command[@]}"
  fi
}
credential_blob_is_root_0600() {
  [[ "$(sudo -n stat -c '%U:%G %a' "$CREDSTORE")" == "root:root 600" ]]
}
unit_loads_credential() {
  systemctl cat "$UNIT" | grep -qxF "$CREDENTIAL_LINE"
}
running_unit_holds_credential() {
  systemctl is-active --quiet "$UNIT" \
    && sudo -n test -f "/run/credentials/$UNIT/anthropic_api_key"
}
credential_last4() {
  # Decrypts in a transient unit exactly as the service does; prints last 4 only.
  sudo -n "$SCRIPT_DIR/run-with-anthropic-key.sh" "$PYTHON" manage_anthropic_key.py status \
    | "$PYTHON" -c 'import json, sys; print(json.load(sys.stdin)["last4"])'
}
tiktok_probe() {
  local arguments=(--ignore-config --simulate --no-playlist --socket-timeout 30)
  if impersonation_enabled; then
    arguments+=(--impersonate chrome)
  fi
  "$PYTHON" -m yt_dlp "${arguments[@]}" -- "$PROBE_URL"
}

check "virtualenv exists" test -x "$PYTHON"
check "virtualenv is Python 3.11" python_is_311
check "ffmpeg" command -v ffmpeg
check "ffprobe" command -v ffprobe
check "tesseract" command -v tesseract
check "node 22" node_is_22
# If the providers cannot be read, the checks below would be skipped; fail here.
check "LLM provider configuration is readable" "$PYTHON" "$SCRIPT_DIR/render_unit.py" needs
if needs ollama; then
  check "ollama has both models" ollama_has_models
fi
if needs anthropic; then
  check "encrypted Anthropic credential is root:root 0600" credential_blob_is_root_0600
  check "installed unit loads the Anthropic credential" unit_loads_credential
  check "running service holds the Anthropic credential" running_unit_holds_credential
  if last4="$(credential_last4 2>/dev/null)" && [[ ${#last4} -eq 4 ]]; then
    printf 'PASS  %s\n' "Anthropic credential decrypts (key ends ...$last4)"
  else
    printf 'FAIL  %s\n' "Anthropic credential decrypts"
    FAILURES=$((FAILURES + 1))
  fi
fi
check ".env is a regular file with mode 0600" \
  bash -c '[[ -f .env && ! -L .env && "$(stat -c %a .env)" == 600 ]]'
if impersonation_enabled; then
  check "yt-dlp lists a chrome impersonation target" impersonation_targets_listed
fi
# Live preflight claims a missing publisher-host record, so it runs only once
# this machine already is the recorded publisher; otherwise it would not be
# read-only and would bypass the explicit claim step.
if host_is_publisher >/dev/null 2>&1; then
  printf 'PASS  %s\n' "this machine is the recorded publisher"
  check "production route preflight" preflight_passes
else
  printf 'FAIL  %s\n' "this machine is the recorded publisher"
  printf 'FAIL  %s\n' "production route preflight (skipped until claimed)"
  FAILURES=$((FAILURES + 2))
fi
if [[ -n "$PROBE_URL" ]]; then
  check "TikTok probe (yt_dlp --simulate)" tiktok_probe
fi

if [[ "$FAILURES" -ne 0 ]]; then
  printf '%d check(s) failed.\n' "$FAILURES"
  exit 1
fi
printf 'All checks passed.\n'
