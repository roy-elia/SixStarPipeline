---
owner: roy-elia
status: active
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Working rules: background, traps and commands

Moved verbatim from `AGENTS.md` on 2026-11-24 so the always-loaded file stays
under 200 lines. The rules themselves stay in `AGENTS.md`; section numbers here
match it. Read the section a rule in `AGENTS.md` points to.

## Reading list

Deeper material, in the order you are likely to need it:

- [`docs/pipeline-reference.md`](pipeline-reference.md) — what the system is,
  how it works, what is broken, what is next. Start here if you are new.
- [`docs/field-notes.md`](field-notes.md) — 30 measured findings that are
  expensive to re-derive. Check it before investigating anything.
- [`docs/next-steps.md`](next-steps.md) — open work. Parts are stale; the
  reference names which.
- [`README.md`](../README.md) — feature-level documentation.
- [`docs/go-live.md`](go-live.md) — the staged mock-to-live canary ladder.
- [`docs/codex-migration.md`](codex-migration.md) — host paths, which Python
  is which, and what the previous assistant harness provided that no longer
  exists. Read it once on a new machine or a new tool.

## 1. Never edit the main checkout: why, and what used to enforce it

Two sessions sharing the main checkout on 2026-08-17 produced, in one hour: a
duplicated commit doing the same thing twice, one session committing another's
half-finished files, and a merge conflict on a file both had edited. Nothing was
lost, but only because someone was watching.

**This used to be enforced mechanically and no longer is.** A Claude Code
`PreToolUse` hook denied writes into the main checkout. Codex has no equivalent
in the same shape, so the rule is now yours to keep. See
[`docs/codex-migration.md`](codex-migration.md) §3 for what to put in its
place. The hook script is still at `.claude/hooks/block-main-checkout-edits.sh`
if you want to wire it into something.

## 2. `main` is the trunk: branch history

This was not always true and the old state is still written into older documents,
so it is worth knowing what changed. Until 2026-09-05 the trunk was
`claude/review-fixes` and `main` was a single empty "Initial commit" holding one
README — a worktree cut from `main` contained no project at all, and three
worktrees were sitting in exactly that state. On 2026-09-05 `main` was
fast-forwarded to that branch, the workflow moved onto it, and
`claude/review-fixes` was retired.

`docs/next-steps.md`, `docs/archive/2026-08-24-session-handoff.md` and the plans under
`docs/plans/` still name `claude/review-fixes`. They are dated records of
what was true when they were written and were deliberately left alone; read
`claude/review-fixes` as `main` in them.

## 3. `runs/` and `.env` resolve against the current directory

Settings like `RUN_BUDGET_PATH`, `COMPETITOR_INTELLIGENCE_LEDGER_PATH` and
`AUDIT_RUNS_DIR` are **relative paths**, and `config.py` reads `env_file=".env"`
relative to the process's cwd.

- A worktree gets its own `runs/`. Ledgers, audit logs and captured data written
  there do not appear in the main checkout. That is the isolation working — do
  not read one and conclude the other is empty.
- **Production data lives in the main checkout's `runs/`.** Read it there.
- `new-worktree.sh` symlinks `.env`; without it a worktree silently falls back to
  defaults, and `Settings` is `extra="ignore"`, so nothing tells you.

## 4. `Settings(extra="ignore")` will not catch a typo

A mistyped field in `Settings(...)` is silently dropped and the store falls back
to its **production** default path. A test doing that reads and writes live data.
Two fixtures did exactly this. Check the field name against `config.py`; the real
ones are `competitor_intelligence_ledger_path` and
`youtube_performance_ledger_path`, not the shorter names you would guess.

## 5. Run pytest with `.venv/bin/python`: why

The shell's `python` is pyenv 3.10.14 linked against Apple SQLite 3.51.0. The
pipeline deploys on `.venv/bin/python` — Python 3.11.0 with bundled SQLite
3.38.4. Seven tests fail under the former and pass under the latter
(`asyncio.timeout`, `rmtree(dir_fd=)` and langgraph `interrupt()` need 3.11; two
ledger tests break on Apple SQLite's WAL behaviour). A conftest guard enforces
this, but you will still waste time if you forget why.

## 6. Do not run the full test suite while the pipeline is rendering: why

`pytest -q` takes 2–6 minutes at ~350 % CPU on 8 cores. Run repeatedly across a
working day it pushed load averages to 15–30 and very likely caused some of the
render timeouts being diagnosed at the time — the watermark scan has a wall-clock
budget, so a saturated box fails it. That day produced 10 renders and 0 posts.

It also trips the scheduler's own `machine_saturated` gate (`load_per_core` over
4.0), which starves renders and makes gate tests fail on ambient load rather than
on their subject.

## 7. Before claiming something is fixed: what `docs/field-notes.md` records

Several expensive findings are recorded there, including which
watermark timeout actually fires and why raising it is the wrong fix.

## 8. An `.env` change does nothing until you restart the agent

`get_settings()` is `@lru_cache`d and the supervisors are long-lived.

```bash
.venv/bin/python manage_launch_agent.py --label <label> restart
```

Note that `--label` precedes the subcommand.

## 9. Git conventions: the incidents behind the first two rules

- **Never `git add -u`.** One commit swept 11 unrelated
  in-progress files and two deletions into a commit about the budget.
- **Guard every command chain with `&&`.** An unguarded block once ran
  `manage_launch_agent.py restart` after a failed cherry-pick, starting the
  supervisor against a tree full of `>>>>>>>` markers; it crash-looped with
  `SyntaxError` until `git cherry-pick --abort`.

## Commands

| Task | Command |
|---|---|
| Start a session | `./new-worktree.sh <short-name>` |
| Python tests | `.venv/bin/python -m pytest -q` (see section 6 before a full run) |
| Python lint (CI) | `ruff check .` |
| Watermark lint and tests (CI, from `watermark/`) | `npm ci`, `npm run lint`, `npm test` |
| Noisy command, bounded output | `bin/q <command>` |
| Zero-cost verification | `docs/pipeline-reference.md` §17 ("Zero-cost verification") |
| Health check (standard) | `bash .github/scripts/ai-health-check.sh` |
