# Working in this repository

The working rules live in `AGENTS.md`, imported here so it stays authoritative:

@AGENTS.md

It is the canonical copy so that Claude Code, Codex and anything else read the
same rules and they cannot drift apart. This file exists only to point there.

Orientation, in the order you are likely to need it:

- [`docs/pipeline-reference.md`](docs/pipeline-reference.md) — what the system is,
  how it works, what is broken, what is next.
- [`docs/field-notes.md`](docs/field-notes.md) — measured findings that are
  expensive to re-derive. Check before investigating anything.
- [`docs/codex-migration.md`](docs/codex-migration.md) — what the assistant
  harness provided, and what replaces it.

## Token and context efficiency

- Fresh session: read only the local, untracked `state/sixstar-pipeline/HANDOFF.md` first when it exists. Do not load old chat history unless the handoff says it is necessary.
- Keep replies and tool output concise.
- Never print or read more than 200 lines of a file at once; use named ranges.
- Use `rg -m 20` for discovery.
- Run `git diff --stat` before any named-file diff.
- Run noisy builds, tests, logs, Docker commands, and long scripts through `bin/q`.
- Delegate broad, read-only repository exploration to the `repo-scout` agent. Do not delegate small reads, edits, or external writes, and never delegate from a scout.
- `bin/claude-fast` for routine/scaffolding work; `bin/claude-deep` for difficult debugging or architecture. `bin/claude-job` runs fresh bounded print-mode jobs.
- Before a manual `/compact` or task completion, invoke `/handoff`.
- Prefer shell CLIs for local work. Use MCP only when it supplies required remote authentication or capability.
- Never expose secrets from `.env`, credentials, or local configuration.
