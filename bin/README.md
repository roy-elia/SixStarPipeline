# bin/

| Command | Use |
|---|---|
| `bin/q CMD ARGS...` | Bounded output, exact exit status. Success: last 30 lines. Failure: first 15 + last 45. Windows: `pwsh bin/q.ps1 CMD ARGS...` |
| `bin/claude-fast [args]` | Claude Code at low effort (routine work). `CLAUDE_FAST_MODEL` optional. |
| `bin/claude-deep [args]` | Claude Code at high effort (hard debugging, architecture). `CLAUDE_DEEP_MODEL` optional. |
| `bin/claude-job "prompt"` | Fresh print-mode JSON job: 8 turns, no persisted session, no permission prompts (denied), budget `CLAUDE_JOB_BUDGET_USD` (default 1). Set `CLAUDE_JOB_CACHE_FRIENDLY=1` for `--exclude-dynamic-system-prompt-sections` (better prompt-cache reuse in automation). |
| `bin/codex-explore`, `bin/token-usage` | Codex/ccusage helpers (see their headers). |

Nothing here schedules or auto-runs jobs.
