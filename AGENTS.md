# Working in this repository

Read this before touching anything. Every rule below exists because breaking it
already cost real time on this project.

Deeper material, in the order you are likely to need it:

- [`docs/PIPELINE_REFERENCE.md`](docs/PIPELINE_REFERENCE.md) — what the system is,
  how it works, what is broken, what is next. Start here if you are new.
- [`docs/FIELD_NOTES.md`](docs/FIELD_NOTES.md) — 30 measured findings that are
  expensive to re-derive. Check it before investigating anything.
- [`docs/NEXT_STEPS.md`](docs/NEXT_STEPS.md) — open work. Parts are stale; the
  reference names which.
- [`README.md`](README.md) — feature-level documentation.
- [`GO_LIVE.md`](GO_LIVE.md) — the staged mock-to-live canary ladder.
- [`docs/CODEX_MIGRATION.md`](docs/CODEX_MIGRATION.md) — host paths, which Python
  is which, and what the previous assistant harness provided that no longer
  exists. Read it once on a new machine or a new tool.

---

## 1. Never edit the main checkout

`~/AlcarazAttackPipeline` is not a workspace. launchd runs both
pipeline supervisors from it, so edits there change code that is executing.

Start every session with:

```bash
./new-worktree.sh <short-name>
```

That branches from `main`, creates the worktree under
`.claude/worktrees/<short-name>`, and symlinks `.env`.

Two sessions sharing the main checkout on 2026-08-17 produced, in one hour: a
duplicated commit doing the same thing twice, one session committing another's
half-finished files, and a merge conflict on a file both had edited. Nothing was
lost, but only because someone was watching.

**This used to be enforced mechanically and no longer is.** A Claude Code
`PreToolUse` hook denied writes into the main checkout. Codex has no equivalent
in the same shape, so the rule is now yours to keep. See
[`docs/CODEX_MIGRATION.md`](docs/CODEX_MIGRATION.md) §3 for what to put in its
place. The hook script is still at `.claude/hooks/block-main-checkout-edits.sh`
if you want to wire it into something.

The one legitimate exception is a session deliberately merging or deploying.

## 2. `main` is the trunk

`main` is the live branch, the one that gets deployed, the GitHub default, and
what the main checkout is on. `new-worktree.sh` branches from it. Merge finished
work back into it.

This was not always true and the old state is still written into older documents,
so it is worth knowing what changed. Until 2026-09-05 the trunk was
`claude/review-fixes` and `main` was a single empty "Initial commit" holding one
README — a worktree cut from `main` contained no project at all, and three
worktrees were sitting in exactly that state. On 2026-09-05 `main` was
fast-forwarded to that branch, the workflow moved onto it, and
`claude/review-fixes` was retired.

`docs/NEXT_STEPS.md`, `docs/SESSION_HANDOFF_2026-08-24.md` and the plans under
`docs/superpowers/` still name `claude/review-fixes`. They are dated records of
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

## 5. Run pytest with `.venv/bin/python`

The shell's `python` is pyenv 3.10.14 linked against Apple SQLite 3.51.0. The
pipeline deploys on `.venv/bin/python` — Python 3.11.0 with bundled SQLite
3.38.4. Seven tests fail under the former and pass under the latter
(`asyncio.timeout`, `rmtree(dir_fd=)` and langgraph `interrupt()` need 3.11; two
ledger tests break on Apple SQLite's WAL behaviour). A conftest guard enforces
this, but you will still waste time if you forget why.

```bash
.venv/bin/python -m pytest -q
```

## 6. Do not run the full test suite while the pipeline is rendering

`pytest -q` takes 2–6 minutes at ~350 % CPU on 8 cores. Run repeatedly across a
working day it pushed load averages to 15–30 and very likely caused some of the
render timeouts being diagnosed at the time — the watermark scan has a wall-clock
budget, so a saturated box fails it. That day produced 10 renders and 0 posts.

It also trips the scheduler's own `machine_saturated` gate (`load_per_core` over
4.0), which starves renders and makes gate tests fail on ambient load rather than
on their subject.

Use targeted test files during pipeline hours. Save full runs for when
`pgrep -f renderEdit.mjs` is quiet. The same applies to `remotion still` /
`render` for verification.

## 7. Before claiming something is fixed

`ruff check .` and the full suite both have to be green — CI runs
`ruff check .`, and `from __future__ import annotations` hides missing imports
from everything except the linter.

Check [`docs/FIELD_NOTES.md`](docs/FIELD_NOTES.md) before re-deriving a
measurement. Several expensive findings are recorded there, including which
watermark timeout actually fires and why raising it is the wrong fix.

## 8. An `.env` change does nothing until you restart the agent

`get_settings()` is `@lru_cache`d and the supervisors are long-lived.

```bash
.venv/bin/python manage_launch_agent.py --label <label> restart
```

Note that `--label` precedes the subcommand.

## 9. Git conventions

- **Never `git add -u`.** Name the files. One commit swept 11 unrelated
  in-progress files and two deletions into a commit about the budget.
- **Guard every command chain with `&&`.** An unguarded block once ran
  `manage_launch_agent.py restart` after a failed cherry-pick, starting the
  supervisor against a tree full of `>>>>>>>` markers; it crash-looped with
  `SyntaxError` until `git cherry-pick --abort`.
- **The git stash stack is shared across all worktrees.** Never bare
  `git stash` / `git stash pop` — you could pop another session's work. Prefer a
  temporary WIP commit; if you must stash, use `git stash push -u -m "<tag>"`,
  capture the SHA from `git stash list --format='%H %gs'`, restore with
  `git stash apply <sha>`, then drop it.
- Commit messages describe the behaviour change in plain language ("Stop the trim
  producing renders the pipeline then throws away"), not the mechanism.
- **zsh needs quoted globs**: `grep -r --include="*.py"`, not `--include=*.py`.

## 10. House style for anything a human reads

Plain. State the finding and the reason. No marketing tone, no comparison tables
where a sentence works, no emoji headers, no bolded superlatives, no "Great
question", no closing summary of a summary. Lead with the decision or the
finding; give the reason once.

This applies to chat responses, commit messages, and user-facing output the
pipeline generates.

---

## Fast orientation

```bash
.venv/bin/python manage_launch_agent.py status   # are the supervisors up?
.venv/bin/python diagnose.py                     # one read-only pass over deps
.venv/bin/python operations.py status            # local projection
```

If cycles are exiting 21 with no stage events, read
`runs/.alcaraz-attack-pipeline-audit/<thread>/latest_state.json` `logs[-1]`
**first**, not `events.jsonl` — `preflight_failed` carries an empty payload. Then
check `ollama list`.

Exit 21 is `EXIT_PIPELINE_ERROR`, the generic bucket. It covers preflight
failures, scout crashes, render failures and OAuth rejections alike. It is not a
diagnosis.

When reading the audit store, always filter `thread_id != "local"` — the test
suite writes to the same store and dominates the counts.

## Zero-cost verification

```bash
.venv/bin/python simulate_pipeline.py --local-llm
.venv/bin/python supervisor.py --dry-run -- --accounts example_creator_a
.venv/bin/python run_pipeline.py --accounts example_creator_a \
  --route youtube_to_tiktok --preflight-only
```

None of these discover, render, message Telegram, or publish.
