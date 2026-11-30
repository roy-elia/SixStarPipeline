#!/bin/bash
# PreToolUse hook: keep sessions out of the main checkout, and keep Claude Code
# from reading the pipeline's Anthropic key out of the Keychain.
#
# launchd runs both pipeline supervisors from the main checkout ($HOME/AlcarazAttackPipeline),
# so an edit there changes code that is executing. On 2026-08-17 two sessions
# sharing it produced, within an hour: a duplicated commit doing the same work
# twice, one session committing another session's half-finished files, and a
# merge conflict on a file both had edited.
#
# Worktrees under .claude/worktrees/ are allowed - that is the whole point.
# Set ALCARAZ_ALLOW_MAIN_EDIT=1 for a session that is deliberately merging or
# deploying in the main checkout.

set -uo pipefail

MAIN="${ALCARAZ_MAIN_CHECKOUT:-${HOME:-}/AlcarazAttackPipeline}"
WORKTREES="$MAIN/.claude/worktrees/"

payload="$(cat)"

# Keychain guard, for Bash. The pipeline's Anthropic key lives in the login
# Keychain; this stops Claude Code itself from reading it back. It does not stop
# other processes running as this user - see docs/field-notes.md. Checked before
# the ALCARAZ_ALLOW_MAIN_EDIT escape hatch, which must not unlock it.
tool="$(printf '%s' "$payload" | jq -r '.tool_name // empty' 2>/dev/null)"
if [ "$tool" = "Bash" ]; then
    command="$(printf '%s' "$payload" | jq -r '.tool_input.command // empty' 2>/dev/null)"
    lowered="$(printf '%s' "$command" | tr '[:upper:]' '[:lower:]')"
    case "$lowered" in
        *find-generic-password*|*dump-keychain*|*com.alcarazattack.anthropic-api-key*)
            reason="Refusing a command that reads the Keychain or names the pipeline's
Anthropic key item. Use manage_anthropic_key.py status, which reports only the
last four characters."
            jq -n --arg reason "$reason" '{
                hookSpecificOutput: {
                    hookEventName: "PreToolUse",
                    permissionDecision: "deny",
                    permissionDecisionReason: $reason
                }
            }'
            exit 0
            ;;
    esac
    exit 0
fi

if [ "${ALCARAZ_ALLOW_MAIN_EDIT:-}" = "1" ]; then
    exit 0
fi

path="$(printf '%s' "$payload" | jq -r '.tool_input.file_path // .tool_input.notebook_path // empty' 2>/dev/null)"

# No path in the payload means nothing to judge; never block on a parse failure.
[ -z "$path" ] && exit 0

case "$path" in
    /*) abs="$path" ;;
    *)  abs="$PWD/$path" ;;
esac

# Worktrees live inside the main checkout, so they must be tested first.
case "$abs" in
    "$WORKTREES"*)
        exit 0
        ;;
esac

case "$abs" in
    "$MAIN"/*)
        reason="Refusing to edit the main checkout.

  $abs

launchd runs both pipeline supervisors from there, so edits change code that is
running. Two sessions sharing it have already produced a duplicated commit, one
session committing another session's half-finished files, and a merge conflict.

Create your own worktree and work in it:
  ./new-worktree.sh <short-name>

If this session is deliberately merging or deploying, re-run with
ALCARAZ_ALLOW_MAIN_EDIT=1 in the environment."
        jq -n --arg reason "$reason" '{
            hookSpecificOutput: {
                hookEventName: "PreToolUse",
                permissionDecision: "deny",
                permissionDecisionReason: $reason
            }
        }'
        exit 0
        ;;
esac

exit 0
