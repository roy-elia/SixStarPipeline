# Six Star Pipeline

[![CI](https://github.com/roy-elia/SixStarPipeline/actions/workflows/ci.yml/badge.svg)](https://github.com/roy-elia/SixStarPipeline/actions/workflows/ci.yml)

A human-in-the-loop content pipeline that turns **licensed** short-form GTA 6
gameplay clips into vertical edits and publishes them to YouTube Shorts, but
only after a person approves the exact video and metadata in Telegram.

Adapted from my [AlcarazAttackPipeline](https://github.com/roy-elia/AlcarazAttackPipeline)
(tennis) to gaming clips.

It is a multi-stage [LangGraph](https://github.com/langchain-ai/langgraph) state
machine of ten nodes, checkpointed to SQLite so a run can pause at the approval
gate and resume hours later in a different process. Discovery and rendering run
locally (yt-dlp, FFmpeg, Remotion). Most of the engineering went into the parts
that make unattended automation safe: rights checks, digest-bound approvals,
exactly-once publishing, hard spend caps and hardened local storage.

> This repository holds code only. It stores no gameplay footage: downloads and
> renders live in the gitignored `runs/` directory on the operator's machine.

## How a run flows

`build_graph` in `graph.py` wires ten nodes. Every arrow to `END` is a
fail-closed exit: a run that cannot satisfy a gate stops instead of degrading.

```mermaid
flowchart TD
    START([START]) --> preflight
    preflight -->|checks pass| scout
    preflight -->|fail| END([END])
    scout -->|candidates found| strategy
    scout -->|none| END
    strategy -->|new cut| render
    strategy -->|hook-only revision| optimize
    strategy -->|fail| END
    render -->|rendered| trend_intelligence
    render -->|source failover| strategy
    render -->|fail| END
    trend_intelligence --> optimize
    optimize --> publication_options
    publication_options -->|ready| approval
    publication_options -->|fail| END
    approval{{"approval<br/>LangGraph interrupt()<br/>waits for Telegram"}}
    approval -->|approved, digests match| publish
    approval -->|rejected with a reason| revision
    approval -->|rejected| END
    revision -->|retitle| optimize
    revision -->|re-cut or trim| render
    revision -->|new source| strategy
    revision -->|rounds exhausted| END
    publish --> END
```

| Node | What it does | Main code |
|---|---|---|
| `preflight` | Validates config, credentials and the renderer before any side effect | `services/preflight.py` |
| `scout` | Discovers recent clips from approved accounts, then filters on caption, duration, motion and an optional Claude frame check | `services/scraper.py`, `services/source_quality.py`, `services/media_analysis.py`, `services/gta_clip_check.py` |
| `strategy` | Writes a grounded `CreativeBrief`: clip window, hook, edit plan | `agents/strategist.py` |
| `render` | Renders a 1080x1920 edit with Remotion, detecting and avoiding source creator marks | `services/renderer.py`, `watermark/` |
| `trend_intelligence` | Ranks bounded public metadata signals for the optimizer | `agents/trend_intelligence.py` |
| `optimize` | Generates title, caption and tags, then validates them against platform rules | `graph.py`, `services/youtube_metadata_rules.py` |
| `publication_options` | Resolves privacy, disclosure and per-platform post settings | `graph.py` |
| `approval` | Pauses with `interrupt()`; the approval worker sends the video to Telegram and resumes the graph | `approval_worker.py`, `services/telegram.py` |
| `revision` | Maps a rejection reason to the cheapest node that can fix it, bounded by `REVISION_MAX_ROUNDS` (default 2) | `services/brief_revision.py` |
| `publish` | Claims the post in a transactional ledger, uploads, and records the provider result | `services/publisher.py`, `services/publish_ledger.py` |

## Key engineering

- **GTA 6 source filtering.** `services/source_quality.py` rejects a source
  whose caption does not name GTA 6, and always rejects captions that name GTA 5,
  GTA Online or GTA RP. With `GTA_CLIP_CHECK_ENABLED`, `services/gta_clip_check.py`
  shows Claude frames from the chosen window and rejects older-GTA footage,
  face-cam commentary and clips where nothing happens. Its answer is fixed enums,
  so no model-written text reaches a log, prompt or chat.
- **Rights ledger.** `services/rights_ledger.py` stores licence grants in SQLite,
  scoped by source account, source platform, destination platform, territory and
  validity window. Live publishing is refused unless an active, complete grant
  covers the exact route; placeholder evidence fails closed.
- **Digest-bound approvals.** The approval interrupt carries a SHA-256 of the
  rendered file and a second SHA-256 over everything that will be posted
  (`_approval_payload_sha256` in `graph.py`): destination, metadata and post
  options. The graph refuses to resume when the reviewer's answer names a
  different render or different post details, so approving one thing can never
  publish another.
- **Transactional publish deduplication.** `PublishLedger.claim` in
  `services/publish_ledger.py` reserves the source, destination and content
  digest in one SQLite transaction before any upload. An upload whose outcome is
  uncertain is marked for operator reconciliation instead of being retried
  blindly. `services/publisher_host.py` pins publishing to a single machine when
  state moves between hosts.
- **Spend limits.** `services/run_budget.py` reserves daily ceilings for scraper
  spend, scraper runs and renders before each side effect. `services/api_spend.py`
  reserves the worst-case cost of every Claude API call before sending it and
  settles from actual usage, so the ledger can overstate spend but never
  understate it. Both use `BEGIN IMMEDIATE`, so concurrent workers serialise.
- **Checkpoint security.** `services/checkpoint_security.py` opens LangGraph's
  SQLite checkpointer with pickle deserialization disabled and keeps state in
  owner-only (0600) files opened without following symlinks.
- **Hardened I/O.** `services/subprocess_security.py` launches FFmpeg and
  Remotion with an allowlisted environment that carries no credentials;
  `services/url_security.py` rejects non-HTTPS source URLs and any that resolve
  to non-public addresses; secrets are `SecretStr` in `config.py` and redacted
  from audit logs by `services/audit.py`.
- **Source-mark avoidance.** A per-account template detector in
  `services/renderer.py` finds a source creator's mark, and
  `services/watermark_avoidance.py` moves or trims the edit onto footage the mark
  never covered. Under an explicit rights grant it may instead crop a mark that
  sits at one edge out of frame. Otherwise the render fails closed and the source
  is retired.

## Tech stack

- **Python 3.11:** LangGraph with the SQLite checkpointer, Pydantic v2 and
  pydantic-settings, httpx, aiosqlite, tenacity, cryptography, yt-dlp
- **Models:** Claude API through the `anthropic` SDK behind a hard spend cap
  (the GTA 6 deployment's setting); OpenAI and local Ollama are also supported
- **Media:** FFmpeg, Remotion 4 (React 19, TypeScript) for composition and
  rendering
- **Integrations:** Telegram Bot API for review, YouTube Data API for
  publishing (a TikTok publisher is also in the code)
- **Deployment:** systemd units for an Oracle Cloud VM (`deploy/oracle-free/`)
- **Tooling:** pytest and pytest-asyncio, Ruff, GitHub Actions

## Quickstart

Requires Python 3.11 and FFmpeg. Node.js is needed only for the Remotion project.

```bash
git clone https://github.com/roy-elia/SixStarPipeline.git
cd SixStarPipeline
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt

# End-to-end run in an isolated temp directory. Every external service
# (discovery, LLM, renderer, Telegram, publishers) is mocked.
.venv/bin/python simulate_pipeline.py
```

To go further, copy `.env.example` to `.env`; its defaults keep every paid or
public side effect mocked.
[`deploy/oracle-free/sixstar.env.example`](deploy/oracle-free/sixstar.env.example)
holds the GTA 6 settings, [`docs/go-live.md`](docs/go-live.md) walks the staged
ladder from mocks to one authorized live destination, and
[`docs/operations.md`](docs/operations.md) documents every feature, setting and
command.

## Tests

2,200+ test functions across 160 test files. [`ci.yml`](.github/workflows/ci.yml)
runs them on every push and pull request, together with `compileall`, Ruff and
the Remotion project's lint, type-check and unit tests.

```bash
MOCK_MODE=true .venv/bin/python -m pytest -q
.venv/bin/ruff check .
npm ci --prefix watermark && npm run --prefix watermark lint && npm test --prefix watermark
```

A full render integration test (900 frames) is opt-in with
`RUN_RENDER_INTEGRATION=1`.

## Responsible use

- **Licensed or permissioned footage only.** Live publishing requires
  `SOURCE_RIGHTS_CONFIRMED=true`, an explicit approved-account list and an active
  rights-ledger grant for the exact source, destination and territory.
- **A human approves every publish.** Nothing posts without a Telegram approval
  bound to the exact video and metadata. The one exception is an opt-in,
  off-by-default setting (`AUTO_APPROVE_AVOIDED_SOURCE_MARKS`) for renders where
  a detected mark was avoided.
- **It never removes other creators' marks.** The pipeline detects a source
  creator's watermark in order to avoid it. It never erases, inpaints, blurs or
  covers that mark; if the edit cannot avoid it, the render fails. The only mark
  it adds is the channel's own sign-off.

## Repository layout

| Path | Contents |
|---|---|
| `graph.py`, `models.py`, `config.py` | Graph definition, state and schemas, typed settings |
| `agents/` | Strategist and trend-intelligence nodes |
| `services/` | Discovery, analysis, rendering, review, publishing, ledgers, security |
| `metadata_engine/` | Weekly Claude analysis of public YouTube metadata, used to draft titles and tags |
| `watermark/` | Remotion project (TypeScript) for the edit and the channel sign-off |
| `*_worker.py`, `scheduler.py`, `supervisor.py` | Approval, feedback and performance workers; scheduling |
| `manage_*.py` | Operator CLIs for rights, sources, keys, budgets and deployment |
| `deploy/` | systemd and VM deployment files |
| `docs/` | Operations guide, go-live ladder, architecture reference, field notes |
| `tests/` | pytest suite |

Some internal names (the `AlcarazEdit` Remotion composition, storage prefixes,
service labels) still carry the original project's name so that existing state
and deployments keep working.

## License

[MIT](LICENSE)
