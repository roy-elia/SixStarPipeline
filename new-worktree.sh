#!/bin/bash
# Create an isolated worktree for one working session.
#
# Two mistakes this exists to prevent, both of which have cost real time:
#
#   1. Branching from the wrong base. Until 2026-09-05 the trunk was
#      `claude/review-fixes` and `main` was an empty "Initial commit" holding
#      only a README, so a worktree cut from `main` had no project in it at
#      all. `main` is the trunk now; this script tracks whatever BASE_BRANCH
#      says, so change it here rather than in anyone's habits.
#   2. Editing the main checkout. launchd runs both supervisors from there, and
#      two sessions sharing it have already produced a duplicated commit, one
#      session committing another's half-finished files, and a merge conflict.
#
# Usage: ./new-worktree.sh <short-name>

set -euo pipefail

BASE_BRANCH="main"

mode="create"
if [ "${1:-}" = "--done" ]; then
    mode="done"
    shift
fi

name="${1:-}"
if [ -z "$name" ]; then
    echo "usage: $0 <short-name>          create a worktree" >&2
    echo "       $0 --done <short-name>   remove it, keeping the branch" >&2
    echo "example: $0 caption-rewrite" >&2
    exit 2
fi

if ! [[ "$name" =~ ^[a-z0-9][a-z0-9-]*$ ]]; then
    echo "error: name must be lowercase letters, digits and dashes" >&2
    exit 2
fi

root="$(git rev-parse --show-toplevel)"
# A worktree's toplevel is itself, so resolve to the main checkout either way.
root="$(git -C "$root" rev-parse --path-format=absolute --git-common-dir)"
root="$(dirname "$root")"

path="$root/.claude/worktrees/$name"
branch="claude/$name"

if [ "$mode" = "done" ]; then
    if [ ! -e "$path" ]; then
        echo "error: no worktree at $path" >&2
        exit 1
    fi
    dirty="$(git -C "$path" status --porcelain | wc -l | tr -d ' ')"
    if [ "$dirty" != "0" ]; then
        echo "error: $name has $dirty uncommitted change(s); commit or stash first" >&2
        git -C "$path" status --short >&2
        exit 1
    fi
    unmerged="$(git -C "$root" rev-list --count "$BASE_BRANCH..$branch" 2>/dev/null || echo 0)"
    if [ "$unmerged" != "0" ]; then
        echo "warning: $branch has $unmerged commit(s) not in $BASE_BRANCH" >&2
        echo "the branch is kept, so nothing is lost - merge it when ready" >&2
    fi
    git -C "$root" worktree remove "$path"
    echo "removed $path (branch $branch kept)"
    exit 0
fi

if [ -e "$path" ]; then
    echo "error: $path already exists" >&2
    exit 1
fi
if git -C "$root" show-ref --verify --quiet "refs/heads/$branch"; then
    echo "error: branch $branch already exists" >&2
    exit 1
fi
if ! git -C "$root" show-ref --verify --quiet "refs/heads/$BASE_BRANCH"; then
    echo "error: base branch $BASE_BRANCH not found" >&2
    exit 1
fi

ensure_main_checkout_guard() {
    # The project-level hook in .claude/settings.json only covers sessions whose
    # project directory IS the main checkout. A worktree session reaching into it
    # loads its own settings and is not gated - which is exactly how two sessions
    # collided on 2026-08-17. The user-level copy closes that, but it lives in an
    # untracked file, so it is installed here rather than left to memory.
    local settings="$HOME/.claude/settings.json"
    local hook="$root/.claude/hooks/block-main-checkout-edits.sh"

    [ -x "$hook" ] || return 0
    command -v jq >/dev/null 2>&1 || {
        echo "note: jq not found; skipped installing the main-checkout guard" >&2
        return 0
    }

    mkdir -p "$(dirname "$settings")"
    [ -f "$settings" ] || printf '{}\n' > "$settings"

    if jq -e --arg cmd "$hook" \
        '[.. | objects | select(has("command")) | .command] | index($cmd) != null' \
        "$settings" >/dev/null 2>&1; then
        return 0
    fi

    local tmp
    tmp="$(mktemp)"
    if ! jq --arg cmd "$hook" '
        .hooks //= {} |
        .hooks.PreToolUse //= [] |
        .hooks.PreToolUse += [{
            matcher: "Edit|Write|NotebookEdit",
            hooks: [{
                type: "command",
                command: $cmd,
                timeout: 10,
                statusMessage: "Checking worktree isolation"
            }]
        }]
    ' "$settings" > "$tmp" 2>/dev/null; then
        echo "warning: could not merge the guard into $settings; left it untouched" >&2
        rm -f "$tmp"
        return 0
    fi

    # That file also holds plugins, theme and TUI settings. Never replace it with
    # something that does not parse.
    if ! jq -e . "$tmp" >/dev/null 2>&1; then
        echo "warning: refusing to write invalid JSON to $settings" >&2
        rm -f "$tmp"
        return 0
    fi

    local backup="$settings.bak.$(date +%Y%m%d-%H%M%S)"
    cp -p "$settings" "$backup"
    mv "$tmp" "$settings"
    echo "Installed the main-checkout guard into $settings"
    echo "  (backup: $backup - run /hooks or restart to load it)"
}

ensure_main_checkout_guard

git -C "$root" worktree add -b "$branch" "$path" "$BASE_BRANCH"

# config.py reads env_file=".env" relative to the process's cwd, so a worktree
# without this sees none of the credentials and silently falls back to defaults.
# Symlinked rather than copied: one file, one set of secrets on disk.
ln -sfn "$root/.env" "$path/.env"

cat <<EOF

Worktree ready.

  path    $path
  branch  $branch (from $BASE_BRANCH)
  .env    symlinked to the main checkout

Work here, not in $root - launchd runs the supervisors from there.

Note that runs/ is per-worktree: ledgers, audit logs and captured data written
here do NOT appear in the main checkout's runs/, because those settings are
relative paths resolved against cwd. That is the isolation working; just do not
read one and conclude the other is empty.

When the work is done and green:
  git -C "$root" merge $branch
  ./new-worktree.sh --done $name    # removes the worktree, keeps the branch
EOF
