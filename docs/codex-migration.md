---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Moving this project to Codex

> Note: examples in this document come from the tennis version (AlcarazAttackPipeline) that Six Star was adapted from.

What was tied to Claude Code, what carries over untouched, what has to be rebuilt,
and what protection is lost in the move.

Written 2026-09-05. Nothing in the pipeline itself is assistant-specific — it is
Python, Node and launchd, and it does not know or care which tool edits it. The
migration is entirely about the working environment around the code.

Verify the exact Codex config syntax against current Codex documentation before
copying anything in §3; this describes intent and shape, not a guaranteed-current
schema.

---

## 1. What carries over with no work

- **The pipeline.** `graph.py`, `services/`, `watermark/`, `tests/`, all the CLIs.
  Nothing imports an assistant SDK or calls one.
- **The deployment.** Three launchd agents running `.venv/bin/python`. Unaffected.
- **CI.** `.github/workflows/ci.yml` runs `ruff check .` and the suite. Unaffected.
- **The Remotion best-practices skill.** It is tracked at `.agents/skills/`, a
  vendor-neutral path, with `skills-lock.json` recording its upstream
  (`remotion-dev/skills`). `.claude/skills/` was a second copy of the same thing;
  only that copy is Claude-specific. Point Codex at `.agents/skills/` or just read
  the markdown — it is 39 files of Remotion rules, not executable.
- **`new-worktree.sh`.** Plain bash and git. It puts worktrees under
  `.claude/worktrees/`, which is now a slightly odd name but works identically;
  `git worktree` does not care about the path. Renaming it means updating the
  script, the hook, and every existing worktree's registration — not worth it. See
  §5 if you want to anyway.

## 2. What has already been ported for you

| Was | Now | Note |
|---|---|---|
| `CLAUDE.md` | `AGENTS.md` | Codex reads `AGENTS.md` automatically. `CLAUDE.md` now points at it so the two cannot drift. |
| Assistant memory store, 30 files, 1,770 lines | `docs/field-notes.md` | **This is the big one.** It lived at `~/.claude/projects/-Users-example-AlcarazAttackPipeline/memory/`, entirely outside the repo. Codex would never have seen it. It is in Git now. |
| Scattered orientation across five docs | `docs/pipeline-reference.md` | Single entry point. |

The memory store is still on disk at the old path. Nothing reads it any more, but
do not delete it until you are satisfied `field-notes.md` captured what you need.

**Keep adding to `field-notes.md`.** The reason the old store was valuable is that
somebody wrote down every expensive measurement and every eliminated hypothesis.
That habit is what needs to survive the migration, more than the specific file.

## 3. What has to be rebuilt in Codex

### 3.1 The main-checkout guard — the only real loss

`.claude/settings.json` registered a `PreToolUse` hook on `Edit|Write|NotebookEdit`
pointing at `.claude/hooks/block-main-checkout-edits.sh`. That script inspects the
target path and returns a `deny` decision when it lands inside
`~/AlcarazAttackPipeline` but outside `.claude/worktrees/`. It fails
open: a malformed payload or a missing path never blocks.

It exists because launchd runs production supervisors from the main checkout, so
an edit there changes code that is executing. Two sessions sharing it on 2026-08-17
produced a duplicated commit, one session committing another's half-finished
files, and a merge conflict — inside one hour.

**Codex has no per-tool deny hook in that shape.** Options, roughly in order of
how much protection they actually give:

1. **Sandbox the workspace.** Codex's sandbox restricts writes to the working
   directory by default. Run Codex *from the worktree*, not from
   `~/AlcarazAttackPipeline`, and a write to the main checkout is
   outside the writable root. This is the closest equivalent and needs no custom
   code — it just needs the habit of starting in the right directory.
2. **Make the main checkout read-only to yourself when you are not deploying.**
   `chmod -R a-w` on the tracked files is blunt and will fight with launchd's
   `runs/` writes, so scope it to source: the top-level `.py` files, `services/`,
   `agents/`, `watermark/src/`. Reverse it for a deploy.
3. **A pre-commit hook in the main checkout** that refuses a commit whose worktree
   is the main checkout unless `ALCARAZ_ALLOW_MAIN_EDIT=1`. This catches the
   commit rather than the edit, which is later but still before damage.
4. **Convention only**, backed by `AGENTS.md` §1. This is what you have today if
   you do nothing.

The hook script is still tracked at `.claude/hooks/block-main-checkout-edits.sh`.
It reads a JSON payload on stdin and emits a JSON decision, so it is adaptable if
Codex grows a compatible hook point.

### 3.2 Command approvals

`.claude/settings.local.json` held ~45 individually approved Bash patterns,
accumulated one prompt at a time — sqlite queries against specific ledgers, ffmpeg
probe invocations, `npx remotion *`, and so on. It is a record of what was
actually run, not a security boundary.

Codex's model is different: an approval policy plus a sandbox mode, rather than a
per-command allowlist. There is no useful mechanical translation. The practical
move is to pick a sandbox/approval setting you are comfortable with and let it
prompt you, which is how that list got built in the first place.

One thing worth carrying over deliberately: **read-only ledger queries are safe
and you will run them constantly.** The queries in
`docs/pipeline-reference.md` §9 and `AGENTS.md` are all read-only.

### 3.3 The scratchpad

Claude Code provided a per-session scratch directory under `/private/tmp/claude-501/`
and several `settings.local.json` entries reference paths inside it. Those paths
are dead. Use any temp directory, but **not** the repo — `runs/` is gitignored but
also meaningful to the pipeline, so do not scratch there.

Note that the host is disk-constrained: `resource_min_free_disk_gb` defaults to
4.0 and the scheduler skips a cycle below it. Do not leave multi-gigabyte scratch
files around.

## 4. Environment facts a fresh Codex session will not know

These are not in the repo anywhere else.

| Thing | Value |
|---|---|
| Main checkout | `~/AlcarazAttackPipeline` |
| Live branch | `main` — the trunk, the GitHub default, and what the main checkout is on. It was an empty initial commit until 2026-09-05, when the trunk moved onto it from `claude/review-fixes`. Older docs still name the old branch. |
| Runtime Python | `~/AlcarazAttackPipeline/.venv/bin/python` (3.11.0) |
| Shell Python | pyenv 3.10.14 — **7 tests fail under it**, see `AGENTS.md` §5 |
| Upscale Python | `.venv-vsr` — this is the one with cv2 and torch |
| Ad-hoc cv2/numpy | `$HOME/.pyenv/shims/python3` (3.10, cv2 4.10, numpy 2.2) |
| FFmpeg for the watermark prefilter | `/opt/homebrew/bin/ffmpeg` — `npx remotion ffmpeg` cannot do it |
| OCR | macOS Vision via `services/macos_vision_ocr.swift` (Tesseract is explicit fallback only) |
| Local models | Ollama: `qwen2.5:7b`, `qwen2.5vl:3b` — both hard preflight requirements |
| Secrets | `.env` in the main checkout, symlinked into each worktree. Not in Git. |
| OAuth tokens | private `0600` token store under `runs/`, not in `.env` |
| Production data | the **main checkout's** `runs/` — a worktree's `runs/` is its own |
| LaunchAgent plists | `~/Library/LaunchAgents/com.alcarazattack.*.plist` |
| Uptime | two healthchecks.io checks, `youtube-to-tiktok` and `tiktok-to-youtube` |

The invalid search-mode supervisor was removed on 2026-09-05. The active
`com.alcarazattack.pipeline.tiktok-to-youtube` supervisor uses named-profile
discovery and owns the shared sidecars while YouTube-to-TikTok Direct Post is
blocked. `manage_launch_agent.py` now rejects either production label when it is
paired with the wrong route, defaults to profile discovery, and never invents
account names. See `docs/pipeline-reference.md` §13.4.

## 5. If you want to rename `.claude/worktrees/`

Not required, and it costs more than it looks. You would need to update
`new-worktree.sh` (the `path` construction and the guard installer),
`.claude/hooks/block-main-checkout-edits.sh` (the `WORKTREES` constant),
`CLAUDE.md`/`AGENTS.md`, and then move every registered worktree with
`git worktree move`, each of which rewrites its `.git` pointer file. A stale
worktree registration is a confusing failure mode.

If you do it anyway, do it when no worktree has uncommitted work, and run
`git worktree list` and `git worktree prune` after.

## 6. Suggested first session in Codex

```bash
cd ~/AlcarazAttackPipeline
./new-worktree.sh codex-shakedown
cd .claude/worktrees/codex-shakedown
```

Then, from inside the worktree:

```bash
ruff check .
.venv/bin/python -m pytest -q          # only when no render is running
.venv/bin/python simulate_pipeline.py --local-llm
```

`pgrep -f renderEdit.mjs` tells you whether a render is in flight. The suite at
~350 % CPU on 8 cores has caused render timeouts before — see
`docs/field-notes.md` under *Host and environment*.

To see the live system without touching it:

```bash
cd ~/AlcarazAttackPipeline
.venv/bin/python manage_launch_agent.py status
.venv/bin/python diagnose.py
.venv/bin/python operations.py status
```

## 7. Things that will bite a new harness specifically

- **`get_settings()` is `@lru_cache`d and the supervisors are long-lived.** An
  `.env` change does nothing until
  `manage_launch_agent.py --label <label> restart`. Note `--label` precedes the
  subcommand.
- **The git stash stack is shared across all worktrees.** Never bare
  `git stash` / `git stash pop`.
- **`Settings(extra="ignore")` silently drops a mistyped field** and falls back to
  the *production* default path, so a careless test reads and writes live data.
- **The audit store mixes test and production rows.** Filter
  `thread_id != "local"` or every count is wrong. This has already produced one
  wrong conclusion in a document that is still in the repo.
- **Do not delete `watermark/`.** A cleanup on 2026-08-20 removed the whole
  Remotion project while following an instruction to trash a `_to_delete/` folder;
  launchd renders from there and every render would have failed once the posting
  window opened.
- **Reading `docs/next-steps.md` alone will mislead you.** Its funnel section
  predates the 2026-08-12 recorder fix, and two of its open items are already
  done. `docs/pipeline-reference.md` §13 says which.
