#!/usr/bin/env bash
#
# server-security-audit.sh — read-only security & architecture reviewer
# ---------------------------------------------------------------------
# Audits a Linux host and (optionally) an application directory for common
# misconfigurations, then prints a prioritized report. It is READ-ONLY:
# it inspects and reports, and never edits, deletes, restarts, or "fixes"
# anything. You act on the findings yourself.
#
# It is written primarily for the Debian/Ubuntu family (the usual VPS image)
# but DETECTS the distro/package manager and degrades gracefully elsewhere,
# and degrades gracefully when not run as root (some checks need root to read
# sshd/sudoers/shadow; those are skipped with a note rather than faked).
#
#   ./server-security-audit.sh                         # host checks
#   sudo ./server-security-audit.sh                    # host checks (fuller: sshd -T, sudoers, shadow)
#   sudo ./server-security-audit.sh --app-dir /srv/pipeline   # + app/secret/git checks
#   sudo ./server-security-audit.sh --app-dir /srv/pipeline --deep  # + full-FS SUID / world-writable scan
#
# Flags:
#   --app-dir PATH   also audit an app directory (.env hygiene, git-committed
#                    secrets, checkpoint DB perms, dependency-audit hints)
#   --deep           filesystem-wide SUID/SGID + world-writable scan (slower)
#   --no-color       plain output (useful for logs / cron / piping to a file)
#   -h | --help      show this help
#
# Exit status: 0 if no CRITICAL findings, 1 if one or more CRITICAL findings
# (so it can gate a deploy step or be watched by a cron/n8n job).

# Deliberately NOT using `set -e`: a single failed probe (missing tool, locked
# file, permission denied) should be skipped, not abort the whole audit.
set -o pipefail 2>/dev/null || true

# ---- flags ------------------------------------------------------------------
APP_DIR=""
DEEP=false
COLOR=true
while [ $# -gt 0 ]; do
  case "$1" in
    --app-dir) APP_DIR="${2:-}"; shift ;;
    --deep)    DEEP=true ;;
    --no-color) COLOR=false ;;
    -h|--help)
      sed -n '2,28p' "$0" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *) printf 'Unknown option: %s (use --help)\n' "$1" >&2; exit 1 ;;
  esac
  shift
done

# Canonicalize a valid application directory before it is ever passed to a
# filesystem command. Invalid paths are reported later and are never scanned.
APP_DIR_VALID=false
if [ -n "$APP_DIR" ] && [ -d "$APP_DIR" ]; then
  APP_DIR="$(cd -- "$APP_DIR" 2>/dev/null && pwd -P)"
  [ -n "$APP_DIR" ] && APP_DIR_VALID=true
fi

# ---- colors (only on a terminal, and only if not disabled) ------------------
if [ -t 1 ] && $COLOR; then
  BOLD=$(printf '\033[1m'); DIM=$(printf '\033[2m')
  RED=$(printf '\033[31m'); GREEN=$(printf '\033[32m')
  YELLOW=$(printf '\033[33m'); CYAN=$(printf '\033[36m'); RESET=$(printf '\033[0m')
else
  BOLD=""; DIM=""; RED=""; GREEN=""; YELLOW=""; CYAN=""; RESET=""
fi

# ---- finding accumulator ----------------------------------------------------
# Every check reports via finding(); counters drive the summary, and CRIT/WARN
# recommendations are collected into ACTIONS[] for the prioritized to-do list.
CRIT=0; WARN=0; INFO=0; OKC=0
declare -a ACTIONS=()

finding() {
  # $1 = CRIT|WARN|INFO|OK   $2 = message   $3 = (optional) recommendation
  local level="$1" msg="$2" rec="${3:-}"
  case "$level" in
    CRIT) printf '  %s[CRIT]%s %s\n' "$RED$BOLD" "$RESET" "$msg"; CRIT=$((CRIT+1)) ;;
    WARN) printf '  %s[WARN]%s %s\n' "$YELLOW" "$RESET" "$msg"; WARN=$((WARN+1)) ;;
    INFO) printf '  %s[info]%s %s\n' "$CYAN" "$RESET" "$msg"; INFO=$((INFO+1)) ;;
    OK)   printf '  %s[ ok ]%s %s\n' "$GREEN" "$RESET" "$msg"; OKC=$((OKC+1)) ;;
  esac
  if [ -n "$rec" ] && { [ "$level" = CRIT ] || [ "$level" = WARN ]; }; then
    printf '         %s-> %s%s\n' "$DIM" "$rec" "$RESET"
    ACTIONS+=("$level|$rec")
  fi
}

section() { printf '\n%s== %s ==%s\n' "$BOLD" "$1" "$RESET"; }
have()    { command -v "$1" >/dev/null 2>&1; }

IS_ROOT=false; [ "$(id -u)" -eq 0 ] && IS_ROOT=true

# ---- environment detection --------------------------------------------------
OS="$(uname -s)"
DISTRO_NAME="$OS"
if [ -r /etc/os-release ]; then
  # shellcheck disable=SC1091
  . /etc/os-release
  DISTRO_NAME="${PRETTY_NAME:-$OS}"
fi
PKG=""
if   have apt-get; then PKG=apt
elif have dnf;     then PKG=dnf
elif have yum;     then PKG=yum
fi

printf '%s%s Server Security Audit %s\n' "$BOLD" "==============================" "$RESET"
printf 'Host: %s%s%s   Kernel: %s   %s\n' "$BOLD" "$(hostname 2>/dev/null)" "$RESET" "$(uname -r)" "$DISTRO_NAME"
$IS_ROOT || printf '%sRunning without root: sshd/sudoers/shadow/firewall checks will be limited.%s\n' "$YELLOW" "$RESET"
[ "$OS" != "Linux" ] && printf '%sNote: this host is %s, not Linux — Linux-specific checks will be skipped.%s\n' "$YELLOW" "$OS" "$RESET"

# =============================================================================
# 1. SYSTEM & PATCH STATUS
# =============================================================================
section "System & patch status"
printf '  Uptime:%s\n' "$(uptime -p 2>/dev/null | sed 's/^up/ up/' || echo ' unknown')"

if [ "$PKG" = apt ]; then
  # -s = simulate; no changes made. Requires the package index to be reasonably fresh.
  upg="$(apt-get -s upgrade 2>/dev/null)"
  total=$(printf '%s\n' "$upg" | grep -c '^Inst ')
  sec=$(printf '%s\n'   "$upg" | grep -Eic '^Inst .*(securi|security)')
  if [ "${sec:-0}" -gt 0 ]; then
    finding WARN "$sec security update(s) pending (of $total total)" "Run: sudo apt-get update && sudo apt-get upgrade"
  elif [ "${total:-0}" -gt 0 ]; then
    finding INFO "$total non-security update(s) pending"
  else
    finding OK "No pending updates reported by apt"
  fi
elif [ "$PKG" = dnf ] || [ "$PKG" = yum ]; then
  finding INFO "Package manager is $PKG — check updates with: sudo $PKG check-update"
else
  finding INFO "No supported package manager detected; skipping update check"
fi

if [ -f /var/run/reboot-required ]; then
  finding WARN "A reboot is required to finish applying updates" "Schedule a reboot"
fi

# =============================================================================
# 2. SSH HARDENING
# =============================================================================
section "SSH hardening"
if have sshd || [ -r /etc/ssh/sshd_config ]; then
  # Prefer the EFFECTIVE config (sshd -T, needs root); fall back to files + drop-ins.
  SSHD_T=""
  if have sshd && $IS_ROOT; then SSHD_T="$(sshd -T 2>/dev/null)"; fi
  ssh_get() {
    local key="$1"
    if [ -n "$SSHD_T" ]; then
      printf '%s\n' "$SSHD_T" | awk -v k="$(printf '%s' "$key" | tr 'A-Z' 'a-z')" 'tolower($1)==k{print $2; exit}'
    else
      grep -RhiE "^[[:space:]]*${key}[[:space:]]+" /etc/ssh/sshd_config /etc/ssh/sshd_config.d/*.conf 2>/dev/null | tail -1 | awk '{print $2}'
    fi
  }
  [ -z "$SSHD_T" ] && ! $IS_ROOT && printf '  %s(reading sshd_config files; run as root for the effective config)%s\n' "$DIM" "$RESET"

  prl="$(ssh_get permitrootlogin)"
  case "$prl" in
    yes) finding WARN "PermitRootLogin is 'yes'" "Set 'PermitRootLogin prohibit-password' (or 'no') in sshd_config" ;;
    ""|prohibit-password|without-password|no) finding OK "Root login is key-only or disabled (${prl:-default})" ;;
    *) finding INFO "PermitRootLogin = $prl" ;;
  esac

  pwa="$(ssh_get passwordauthentication)"
  case "$pwa" in
    yes) finding WARN "Password authentication is enabled" "Prefer keys: set 'PasswordAuthentication no' once key login is confirmed working" ;;
    no)  finding OK "Password authentication is disabled (key-only)" ;;
    *)   finding INFO "PasswordAuthentication = ${pwa:-default}" ;;
  esac

  pep="$(ssh_get permitemptypasswords)"
  [ "$pep" = yes ] && finding CRIT "PermitEmptyPasswords is 'yes'" "Set 'PermitEmptyPasswords no' immediately"

  mat="$(ssh_get maxauthtries)"
  if [ -n "$mat" ] && [ "$mat" -gt 6 ] 2>/dev/null; then
    finding INFO "MaxAuthTries is high ($mat); a lower value (e.g. 3-4) slows brute force"
  fi
  sport="$(ssh_get port)"
  [ -n "$sport" ] && [ "$sport" != 22 ] && finding INFO "SSH listening on non-default port $sport"
else
  finding INFO "No SSH server detected on this host"
fi

# =============================================================================
# 3. FIREWALL
# =============================================================================
section "Firewall"
if [ "$OS" = "Darwin" ]; then
  mac_firewall=/usr/libexec/ApplicationFirewall/socketfilterfw
  if [ -x "$mac_firewall" ]; then
    mac_firewall_state="$($mac_firewall --getglobalstate 2>/dev/null || true)"
    if printf '%s' "$mac_firewall_state" | grep -qi 'enabled'; then
      finding OK "macOS application firewall is enabled"
    elif [ -n "$mac_firewall_state" ]; then
      finding WARN "macOS application firewall is disabled" "Enable it in System Settings > Network > Firewall"
    else
      finding INFO "Unable to read macOS application firewall state"
    fi
  else
    finding INFO "macOS application firewall utility is unavailable"
  fi
elif have ufw; then
  if $IS_ROOT; then
    if ufw status 2>/dev/null | grep -qi 'Status: active'; then
      finding OK "ufw is active"
    else
      finding WARN "ufw is installed but inactive" "Enable it after allowing SSH: sudo ufw allow OpenSSH && sudo ufw enable"
    fi
  else
    finding INFO "ufw present; run as root to read its status"
  fi
elif have nft && $IS_ROOT && [ -n "$(nft list ruleset 2>/dev/null)" ]; then
  finding OK "nftables ruleset is present"
elif have iptables && $IS_ROOT; then
  if iptables -S 2>/dev/null | grep -qE '^-P (INPUT|FORWARD) DROP'; then
    finding OK "iptables default DROP policy detected"
  else
    finding WARN "iptables present but no default DROP policy detected" "Confirm a deny-by-default firewall is in place"
  fi
else
  finding WARN "No active host firewall detected" "Install/enable ufw or nftables with a deny-by-default INPUT policy"
fi

# =============================================================================
# 4. LISTENING PORTS / EXPOSED SERVICES
# =============================================================================
# The highest-value check for a VPS: what is reachable, and is it bound to a
# public interface (0.0.0.0 / ::) vs loopback (127.0.0.1 / ::1)?
section "Listening services & exposure"

port_label() {
  case "$1" in
    22) echo "SSH" ;; 80) echo "HTTP" ;; 443) echo "HTTPS" ;;
    5678) echo "n8n" ;; 11434) echo "Ollama" ;;
    5432) echo "PostgreSQL" ;; 3306) echo "MySQL/MariaDB" ;;
    6379) echo "Redis" ;; 27017) echo "MongoDB" ;;
    9200|9300) echo "Elasticsearch" ;; 5900) echo "VNC" ;; 3389) echo "RDP" ;;
    *) echo "" ;;
  esac
}
# services that must NEVER face the public internet unauthenticated
is_datastore_port() { case "$1" in 5432|3306|6379|27017|9200|9300|5900|3389) return 0 ;; *) return 1 ;; esac; }
# services that should sit behind a proxy/auth if public (app layer / your pipeline)
is_app_port()       { case "$1" in 5678|11434) return 0 ;; *) return 1 ;; esac; }

is_public_bind() {
  case "$1" in
    0.0.0.0|"::"|"[::]"|"*") return 0 ;;
    127.0.0.1|"::1"|"[::1]"|localhost) return 1 ;;
    *) return 0 ;;  # a specific (non-loopback) IP is still reachable beyond localhost
  esac
}

listener_src=""
listener_skip_reason=""
if [ "$OS" != "Linux" ]; then
  # BSD/macOS netstat uses a different flag grammar; invoking Linux's `-tlpn`
  # can block while parsing `-p` as a protocol argument. Host listener auditing
  # is intentionally Linux-only, but the application checks below still run.
  listener_skip_reason="non-Linux host; skipping Linux listener inventory"
elif have ss; then
  listener_src="ss"
elif have netstat; then
  listener_src="netstat"
fi

if [ -n "$listener_skip_reason" ]; then
  finding INFO "$listener_skip_reason"
elif [ -z "$listener_src" ]; then
  finding INFO "Neither ss nor netstat found; skipping port inventory"
else
  # Feed the loop via process substitution (NOT a pipe) so finding()'s counters
  # persist in the current shell instead of dying in a subshell.
  found_any=false
  while read -r local; do
    [ -z "$local" ] && continue
    addr="${local%:*}"; port="${local##*:}"
    case "$port" in ''|*[!0-9]*) continue ;; esac
    found_any=true
    label="$(port_label "$port")"; disp="port $port${label:+ ($label)}"
    if is_public_bind "$addr"; then
      if is_datastore_port "$port"; then
        finding CRIT "$disp is exposed on $addr (public)" "Bind it to 127.0.0.1 and reach it via SSH tunnel or an internal network only"
      elif is_app_port "$port"; then
        finding WARN "$disp is exposed on $addr (public)" "Put it behind a reverse proxy with auth/TLS, or bind to 127.0.0.1"
      else
        finding INFO "$disp reachable on $addr"
      fi
    else
      finding OK "$disp bound to loopback ($addr)"
    fi
  done < <(
    if [ "$listener_src" = ss ]; then
      ss -tlnH 2>/dev/null | awk '{print $4}'
    else
      netstat -tlpn 2>/dev/null | awk 'NR>2 && $6=="LISTEN"{print $4}'
    fi
  )
  $found_any || finding INFO "No listening TCP sockets detected"
  $IS_ROOT || printf '  %s(run as root to also see which process owns each port)%s\n' "$DIM" "$RESET"
fi

# =============================================================================
# 5. USERS & AUTHENTICATION
# =============================================================================
section "Users & authentication"
# Any UID-0 account other than root is a privilege backdoor.
uid0="$(awk -F: '($3==0){print $1}' /etc/passwd 2>/dev/null | grep -v '^root$')"
if [ -n "$uid0" ]; then
  finding CRIT "Non-root UID-0 account(s): $(echo "$uid0" | tr '\n' ' ')" "Remove or demote these accounts"
else
  finding OK "root is the only UID-0 account"
fi

if $IS_ROOT && [ -r /etc/shadow ]; then
  empty="$(awk -F: '($2==""){print $1}' /etc/shadow 2>/dev/null)"
  if [ -n "$empty" ]; then
    finding CRIT "Account(s) with EMPTY password: $(echo "$empty" | tr '\n' ' ')" "Set a password or lock: sudo passwd -l <user>"
  else
    finding OK "No accounts with empty passwords"
  fi
  nopw="$(grep -REl 'NOPASSWD' /etc/sudoers /etc/sudoers.d/ 2>/dev/null)"
  [ -n "$nopw" ] && finding WARN "Passwordless sudo (NOPASSWD) configured in: $(echo "$nopw" | tr '\n' ' ')" "Confirm each NOPASSWD rule is intentional and tightly scoped"
else
  finding INFO "Run as root to check for empty passwords and NOPASSWD sudo rules"
fi

# Accounts that can actually log in interactively (informational inventory).
shells="$(awk -F: '($7 ~ /(bash|zsh|sh|fish)$/){print $1}' /etc/passwd 2>/dev/null | tr '\n' ' ')"
[ -n "$shells" ] && finding INFO "Login-capable accounts: $shells"

# =============================================================================
# 6. INTRUSION PREVENTION
# =============================================================================
section "Intrusion prevention"
if [ "$OS" != "Linux" ]; then
  finding INFO "fail2ban check is Linux-only; skipping on $OS"
elif have fail2ban-client; then
  if systemctl is-active fail2ban >/dev/null 2>&1 || pgrep -x fail2ban-server >/dev/null 2>&1; then
    finding OK "fail2ban is installed and running"
  else
    finding WARN "fail2ban is installed but not running" "Start/enable it: sudo systemctl enable --now fail2ban"
  fi
else
  finding WARN "fail2ban not installed" "Install it to throttle SSH brute-force: sudo apt-get install fail2ban"
fi

# =============================================================================
# 7. FILE PERMISSIONS
# =============================================================================
section "File permissions"
# SSH key material for the invoking user (and root, if root).
check_ssh_keys() {
  local who="$2" d="$1/.ssh"
  [ -d "$d" ] || return 0
  local dperm; dperm="$(stat -c '%a' "$d" 2>/dev/null)"
  [ -n "$dperm" ] && [ "${dperm: -1}" != 0 ] && finding WARN "$who ~/.ssh is group/world-accessible ($dperm)" "chmod 700 $d"
  local k
  while read -r k; do
    [ -z "$k" ] && continue
    local p; p="$(stat -c '%a' "$k" 2>/dev/null)"
    case "$p" in ""|600|400) : ;; *) finding WARN "$who private key $k has perms $p" "chmod 600 $k" ;; esac
  done < <(find "$d" -maxdepth 1 -type f ! -name '*.pub' ! -name 'known_hosts*' ! -name 'config' ! -name 'authorized_keys' 2>/dev/null)
}
check_ssh_keys "$HOME" "your"
$IS_ROOT && [ "$HOME" != /root ] && check_ssh_keys /root "root's"

# Core auth files.
sp="$(stat -c '%a' /etc/shadow 2>/dev/null)"
case "$sp" in ""|600|640|400) [ -n "$sp" ] && finding OK "/etc/shadow permissions are $sp" ;; *) finding WARN "/etc/shadow permissions are $sp (too open)" "chmod 640 /etc/shadow" ;; esac

# World-writable files. Default: just /etc + app dir (fast). --deep: whole FS.
scan_roots=(/etc)
$APP_DIR_VALID && scan_roots+=("$APP_DIR")
$DEEP && scan_roots=(/)
ww="$(find "${scan_roots[@]}" -xdev -type f -perm -0002 2>/dev/null | head -20)"
if [ -n "$ww" ]; then
  finding WARN "World-writable file(s) found (showing up to 20):" "Review and tighten: chmod o-w <file>"
  printf '%s\n' "$ww" | sed 's/^/         /'
else
  finding OK "No world-writable files in scanned paths"
fi

# SUID/SGID inventory is informational (many are legitimate). Full FS only on --deep.
if $DEEP; then
  suid_count="$(find / -xdev \( -perm -4000 -o -perm -2000 \) -type f 2>/dev/null | wc -l | tr -d ' ')"
  finding INFO "$suid_count SUID/SGID binaries present (review against a known-good baseline)"
else
  printf '  %s(pass --deep for a filesystem-wide SUID/SGID and world-writable scan)%s\n' "$DIM" "$RESET"
fi

# =============================================================================
# 8. DOCKER (if present) — relevant if n8n / services run in containers
# =============================================================================
if have docker; then
  section "Docker"
  # Membership in the 'docker' group (or a world-accessible socket) is effectively root.
  sock=/var/run/docker.sock
  if [ -S "$sock" ]; then
    sperm="$(stat -c '%a' "$sock" 2>/dev/null)"
    case "$sperm" in *[2367]) finding INFO "docker.sock perms $sperm — anyone in the docker group has root-equivalent access" ;; esac
  fi
  if docker ps >/dev/null 2>&1; then
    while read -r cname; do
      [ -z "$cname" ] && continue
      priv="$(docker inspect --format '{{.HostConfig.Privileged}}' "$cname" 2>/dev/null)"
      [ "$priv" = true ] && finding WARN "Container '$cname' runs --privileged" "Drop privileged mode unless strictly required"
    done < <(docker ps --format '{{.Names}}' 2>/dev/null)
    finding OK "Enumerated running containers for privileged mode"
  else
    finding INFO "Docker present but not queryable as this user (need root or docker group)"
  fi
fi

# =============================================================================
# 9. APPLICATION / SECRET HYGIENE (--app-dir) — tuned to a .env + git project
# =============================================================================
if [ -n "$APP_DIR" ]; then
  section "Application: $APP_DIR"
  if [ ! -d "$APP_DIR" ]; then
    finding WARN "--app-dir path does not exist: $APP_DIR"
  else
    # .env file: must not be readable by group/other, must not be tracked by git.
    if [ -f "$APP_DIR/.env" ]; then
      if find "$APP_DIR/.env" -perm -0044 2>/dev/null | grep -q .; then
        finding WARN ".env is readable by group/other" "chmod 600 $APP_DIR/.env"
      else
        finding OK ".env is not group/world-readable"
      fi
    fi

    if [ -d "$APP_DIR/.git" ] || git -C "$APP_DIR" rev-parse --git-dir >/dev/null 2>&1; then
      # A secrets file committed to git is exposed to anyone with repo history.
      if git -C "$APP_DIR" ls-files --error-unmatch .env >/dev/null 2>&1; then
        finding CRIT ".env is TRACKED in git" "Remove from the index and purge history: git rm --cached .env; then rotate the leaked secrets"
      else
        finding OK ".env is not tracked in git"
      fi
      if [ -f "$APP_DIR/.gitignore" ] && grep -qE '(^|/)\.env( |$)|^\.env$' "$APP_DIR/.gitignore" 2>/dev/null; then
        finding OK ".env is listed in .gitignore"
      else
        finding WARN ".env is not in .gitignore" "Add '.env' to .gitignore"
      fi
      # Other secret-shaped files under version control.
      secretf="$(git -C "$APP_DIR" ls-files 2>/dev/null | grep -Ei '\.(pem|key|p12|pfx)$|(^|/)id_(rsa|ed25519|ecdsa)$' | head -10)"
      [ -n "$secretf" ] && { finding WARN "Secret-shaped file(s) tracked in git:" "Remove and rotate"; printf '%s\n' "$secretf" | sed 's/^/         /'; }
      # Inline secrets committed in tracked source (heuristic; false positives possible).
      inline="$(git -C "$APP_DIR" grep -InE '(API_KEY|SECRET|TOKEN|PASSWORD|PRIVATE_KEY)[[:space:]]*[:=][[:space:]]*['\''"]?[A-Za-z0-9/_+.:-]{16,}' -- ':!*.env.example' ':!*test*' ':!*sample*' 2>/dev/null | head -10 | awk -F: '{print $1 ":" $2}')"
      [ -n "$inline" ] && { finding WARN "Possible hardcoded secret(s) in tracked files (verify — may be false positives):" "Move to .env / a secret manager and rotate if real"; printf '%s\n' "$inline" | sed 's/^/         /'; }
    else
      finding INFO "$APP_DIR is not a git repo; skipping git secret checks"
    fi

    # LangGraph/SQLite checkpoints can hold generated content; keep them private.
    ckpt="$(find "$APP_DIR" -maxdepth 2 -name '*.sqlite' -perm -0044 2>/dev/null | head -5)"
    [ -n "$ckpt" ] && { finding INFO "Checkpoint/DB file(s) readable by others:"; printf '%s\n' "$ckpt" | sed 's/^/         /'; }

    # Dependency vulnerability audit hints (run the real audit on the server).
    # Test tooling lives in requirements-dev.txt; a runtime host installs only
    # requirements.txt, but wherever the dev file is present it is installed
    # code too and must be audited alongside the runtime pins.
    reqargs=""
    for reqfile in requirements.txt requirements-dev.txt; do
      [ -f "$APP_DIR/$reqfile" ] && reqargs="$reqargs -r $reqfile"
    done
    if [ -n "$reqargs" ]; then
      if have pip-audit; then
        finding INFO "Running pip-audit on$reqargs (may take a moment)..."
        # Unquoted on purpose: $reqargs is a built-up argument list.
        # shellcheck disable=SC2086
        (cd "$APP_DIR" && pip-audit $reqargs 2>/dev/null | sed 's/^/         /' | head -30)
      else
        finding INFO "Python deps present — audit them: pip install pip-audit && pip-audit$reqargs"
      fi
    fi
    [ -f "$APP_DIR/package.json" ] && finding INFO "Node project present — audit deps: npm audit (in $APP_DIR)"
  fi
fi

# =============================================================================
# 10. KERNEL / NETWORK HARDENING (light touch, sysctl is world-readable)
# =============================================================================
section "Kernel & network hardening"
aslr="$(sysctl -n kernel.randomize_va_space 2>/dev/null)"
case "$aslr" in
  2) finding OK "ASLR fully enabled (kernel.randomize_va_space=2)" ;;
  "") : ;;
  *) finding WARN "ASLR not fully enabled (kernel.randomize_va_space=$aslr)" "Set kernel.randomize_va_space=2" ;;
esac
ipf="$(sysctl -n net.ipv4.ip_forward 2>/dev/null)"
[ "$ipf" = 1 ] && finding INFO "IP forwarding is on — expected only if this host routes/NATs traffic (e.g. Docker)"
for s in fs.protected_symlinks fs.protected_hardlinks; do
  v="$(sysctl -n "$s" 2>/dev/null)"; [ -n "$v" ] && [ "$v" != 1 ] && finding INFO "$s=$v (1 is the hardened default)"
done

# =============================================================================
# SUMMARY / REPORT CARD
# =============================================================================
section "Summary"
printf '  %sCritical: %d   Warnings: %d   Info: %d   OK: %d%s\n' "$BOLD" "$CRIT" "$WARN" "$INFO" "$OKC" "$RESET"

if [ "$CRIT" -gt 0 ]; then
  printf '  Posture: %s%sCRITICAL issues present — address before exposing this host further.%s\n' "$RED" "$BOLD" "$RESET"
elif [ "$WARN" -gt 0 ]; then
  printf '  Posture: %sHardening gaps found — worth closing.%s\n' "$YELLOW" "$RESET"
else
  printf '  Posture: %sNo critical issues in the checks performed.%s\n' "$GREEN" "$RESET"
fi

if [ "${#ACTIONS[@]}" -gt 0 ]; then
  printf '\n  %sPrioritized actions:%s\n' "$BOLD" "$RESET"
  n=1
  for lvl in CRIT WARN; do
    for a in "${ACTIONS[@]}"; do
      case "$a" in
        "$lvl|"*) printf '   %2d. [%s] %s\n' "$n" "$lvl" "${a#*|}"; n=$((n+1)) ;;
      esac
    done
  done
fi

printf '\n  %sThis auditor is read-only and changed nothing. It flags evidence for review;%s\n' "$DIM" "$RESET"
printf '  %sit does not know your intended architecture, so judge each flag against design.%s\n' "$DIM" "$RESET"
printf '\n'

# Non-zero exit on any CRITICAL finding, so this can gate a deploy or alert a job.
[ "$CRIT" -gt 0 ] && exit 1 || exit 0
