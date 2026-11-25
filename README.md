# Alcaraz Attack Pipeline

An approval-gated LangGraph pipeline for repurposing **authorized** short-form
tennis footage between YouTube Shorts and TikTok.

## What it does

1. Discovers recent YouTube Shorts from named profiles with cache-first local
   `yt-dlp`, or uses a charge-capped Apify Actor for TikTok profiles/search.
   After named YouTube profiles fail every quality gate, an optional bounded
   local search fallback can inspect fresh rally/point results. YouTube can fall
   back to Apify only when its separate paid switch is explicitly enabled.
2. Filters for current, high-engagement rallies, points, match points, hot shots,
   and complete emotional payoffs. When local segment mining is enabled, a
   metadata-qualified source up to 12 minutes long is downloaded once and scanned
   in overlapping windows; sustained motion, scene continuity, and late crowd or
   action peaks select one continuous candidate of
   `SOURCE_SEGMENT_TARGET_DURATION_SECONDS` (30–45 seconds normally; 20–45
   seconds only when the short-edit rescue is enabled; default 36).
3. Rejects persistent creator text and obstructive graphics before they can
   reach the renderer. `REJECT_PREEDITED_SOURCE_FORMATS` additionally rejects
   ranking, countdown, and compilation formats; it governs both the metadata
   filter and the local-vision gate, and set to `false` those formats are
   accepted on their own merits. High-resolution 3:4/4:5 sources remain
   eligible only for contain/letterbox framing; local Ollama vision still confirms
   visible competitive tennis action.
4. Preserves the selected action window and renders it at 1080x1920. Normal
   sources produce a preferred 30–45 second edit. The opt-in
   `SOURCE_SHORT_EDIT_RESCUE_ENABLED` tier admits a complete 20–30 second native
   source as a lower-priority tier after the same rights, quality, local-vision,
   and human-approval gates; it never pads or replays footage to reach 30
   seconds. Rendering uses
   uniform contain scaling, clean letterboxing, no zoom, and no watermark.
   Optional generated titles use restrained white text for 1.25 seconds; clip
   labels are capped at 1.5 seconds.
5. Generates a grounded hook and destination metadata using free local Ollama.
6. Sends the exact video, metadata, account, privacy, and interaction settings to
   an authorized Telegram reviewer as two chat messages: the rendered video
   carrying the Approve / Reject / Add feedback keyboard and a short preview,
   then a reply to it holding the untruncated post details.
7. Publishes only after a digest-bound approval and records the typed provider
   result in a transactional deduplication ledger. Public posts include a
   verified permalink; private TikTok posts correctly remain URL-less.

The system ranks observable signals; it cannot guarantee virality. Live
publication is locked until reuse rights and an approved source-account list are
explicitly configured.

YouTube discovery requires no API key or scraper credits with the default
`YOUTUBE_DISCOVERY_PROVIDER=yt_dlp` and
`YOUTUBE_APIFY_FALLBACK_ENABLED=false`. The extractor is unofficial and can need
updating when YouTube changes its site.

`YOUTUBE_SEARCH_FALLBACK_ENABLED` is also free and credential-free. It is
disabled in the example configuration and enabled explicitly per deployment.
Search results still pass through metadata, publication-history, local vision,
and reuse-rights gates; live publishing cannot use a merely discovered channel
without an approved account and an active rights-ledger grant.
When local vision detects a creator/repost watermark on a YouTube candidate,
`YOUTUBE_CLEAN_SOURCE_SUBSTITUTION_ENABLED=true` performs at most two bounded
local metadata searches for the same tennis moment on reviewed official channels. The
original mark is never erased or covered. Any replacement runs through the same
quality, publication-history, and reuse-rights gates, and the search never calls
Apify or another paid API.
Fallback queries receive one deterministic marquee-tournament hint from a local
seasonal calendar, including a short post-event highlights window. No calendar
API is called. `YOUTUBE_SEARCH_TOURNAMENT_OVERRIDE` handles shifted schedules or
an event the target players are known to be attending. Calendar entries cover
only reviewed seasons; an override also requires its season year and an aware
expiry so stale event names cannot persist silently.

`SOURCE_SEGMENT_MINING_ENABLED=true` allows strong points inside longer match
highlights to reach the existing media gate instead of being discarded solely by
container duration. The scan is local and deterministic: FFmpeg samples motion
and one-second audio energy, isolated transition spikes are penalized, and two
non-overlapping windows share one eight-frame local Ollama vision request. Each
window receives a complete structured assessment, so a safely framed alternate
can replace an exciting but cropped first choice without increasing the per-source
vision-call count. The original source URL and timestamps remain intact, so the
renderer reuses the cached download and trims non-destructively. Mining never
bypasses account permissions, publication history, watermark, text, framing,
continuity, or human-approval checks.

With `SOURCE_PREVIEW_ENABLED=true`, known long-form candidates are first acquired
as bounded 360p private previews. Motion and local vision choose a window there;
only a passing preview can trigger the full-quality download. The exact timestamps
are then rechecked against the full file with a second bounded local-vision call,
failed preview and full candidates are deleted, and only a source that passes the
final media gate remains cached.

When local analysis rejects an otherwise strong YouTube source for creator
branding, `YOUTUBE_SAME_MOMENT_MATCH_ENABLED=true` captures a compact local frame
fingerprint and allowlisted tennis names before deleting the branded file. The
pipeline uses those terms for one bounded search across reviewed official channels,
applies cheap metadata gates before downloading at most three 360p previews, and
searches each eligible preview for a contiguous temporal visual match. A verified
replacement can use older official footage because the current creator post already
establishes recency, but every other discovery route keeps the normal age limit.
Candidate previews are always deleted. This path uses FFmpeg and macOS Vision
locally, adds no cloud-model request, and never edits, covers, publishes, or retains
the branded source.

When the underlying point exists only from a different camera angle,
`YOUTUBE_OFFICIAL_ALTERNATIVE_ENABLED=true` may instead mine a distinct point from
the same player/event on a reviewed official channel. It is explicitly logged as
an alternative, receives no same-moment claim, and must still pass the normal local
media, Telegram approval, publication-history, and live reuse-rights gates.

## Quick verification

```bash
.venv/bin/python -m pytest -q
npm run --prefix watermark lint
npm test --prefix watermark
.venv/bin/python simulate_pipeline.py --local-llm
.venv/bin/python supervisor.py --dry-run -- \
  --route youtube_to_tiktok --accounts example_creator_b example_creator_d
```

Before a live canary, validate the exact route without starting discovery,
rendering, Telegram approval, or publication:

```bash
.venv/bin/python run_pipeline.py \
  --accounts example_creator_b example_creator_d \
  --route youtube_to_tiktok \
  --preflight-only
```

Before installing a LaunchAgent, run the stricter deployment contract. It also
rejects unknown settings-shaped `.env` keys, exercises the private watermark
inventory and isolated queue transitions, and prints a non-secret effective
configuration manifest without changing launchd:

```bash
.venv/bin/python manage_launch_agent.py \
  --label com.alcarazattack.pipeline.tiktok-to-youtube \
  verify --route tiktok_to_youtube --discovery-mode profiles \
  --accounts example_creator_a example_creator_c --backup-accounts example_creator_e
```

The full local render integration is opt-in because it renders 900 frames:

```bash
RUN_RENDER_INTEGRATION=1 .venv/bin/python -m pytest -q \
  tests/test_renderer_integration.py
```

The real ProPainter path is separately opt-in and uses only a five-second
synthetic FFmpeg fixture. The repository, dependencies, and weights must already
be installed; the test performs no network downloads:

```bash
RUN_PROPAINTER_INTEGRATION=1 \
PROPAINTER_REPO_DIR=/absolute/path/to/ProPainter \
PROPAINTER_PYTHON_BIN=/absolute/path/to/propainter/python \
.venv/bin/python -m pytest -q tests/test_video_inpainting_integration.py
```

For an operator-supplied full-frame binary mask sequence, the importable
`ProPainterSegmentPipeline` and its CLI repair exactly five seconds, then splice
that interval back into the source while stream-copying the original audio:

```bash
.venv/bin/python remove_watermark_propainter.py input.mp4 \
  --start 00:01:15 \
  --masks /absolute/path/to/mask_frames \
  --output clean.mp4 \
  --propainter-repo /absolute/path/to/ProPainter \
  --propainter-python /absolute/path/to/propainter/python \
  --sub-video-length 80 \
  --confirm-noncommercial-use
```

The mask directory must contain one full-resolution binary PNG per extracted
source frame, in lexical playback order. The command performs no downloads or
API requests. It uses a local CUDA device with fp16 when available, cleans all
temporary frames after success or failure, and refuses incomplete ProPainter
output. Replace `--confirm-noncommercial-use` with a non-secret
`--commercial-license-reference` only when separate permission covers that use.

In the normal renderer path, configured rights-cleared source accounts do not
need operator-supplied masks. The source analyzer detects the short animated
watermark interval, the adapter learns a clean background from neighboring
frames, and it creates a sparse binary mask for each affected frame. Only that
bounded crop and temporal window are sent through ProPainter. The repaired crop
is composited back into the complete source video while the original audio
stream is copied unchanged. If temporal masking or inference is unavailable,
the renderer retains its fixed-mask and clean-timeline fallback paths.

On a Mac, `VIDEO_INPAINTING_BACKEND=propainter_remote` keeps CUDA inference on a
dedicated GPU host. The pipeline sends only bounded crop and mask PNG sequences
through a private SSH tunnel after the renderer verifies the active rights grant.
The worker requires that grant reference, rejects replayed or oversized archives,
and returns signed repaired frames. Any tunnel, worker, GPU, timeout, or
output-validation failure fails the render rather than publishing a partially
repaired asset or one with the mark's span cut out of it.

For a zero-cloud-cost local option, install the separately reviewed MIT
[VideoSubtitleRemover](https://github.com/SysAdminDoc/VideoSubtitleRemover) checkout
and use its STTN/TBE path. This is opt-in and defaults to CPU mode; it does not
require ProPainter weights or a CUDA GPU:

```dotenv
SOURCE_RIGHTS_CONFIRMED=true
APPROVED_SOURCE_ACCOUNTS=rights_cleared_account
SOURCE_WATERMARK_CLEANUP_ACCOUNTS=rights_cleared_account
SOURCE_WATERMARK_TEMPLATE_DIR=runs/watermark-templates
VIDEO_INPAINTING_BACKEND=vsr_local
VSR_REPO_DIR=/absolute/path/to/VideoSubtitleRemover
VSR_PYTHON_BIN=/absolute/path/to/vsr/python
VSR_GPU_INDEX=-1
VSR_MODE=sttn
VSR_LICENSE_REFERENCE=reviewed-vsr-and-backend-license-record
```

`SOURCE_WATERMARK_CLEANUP_ACCOUNTS` only names the accounts that are allowed to
be cleaned. The active rights grant must also carry
`watermark_removal_allowed=true`, recorded only when the agreement explicitly
permits removing or replacing the creator's identifying mark. General
derivative-edit permission is not enough. Add that permission with
`manage_rights.py add ... --watermark-removal-allowed` (or `bulk-add`); grants
created before this field existed default to false. When an existing grant's
cited evidence already covers removal, append an auditable clarification without
rewriting it:

```bash
.venv/bin/python manage_rights.py authorize-watermark-removal <grant-id> \
  --confirm-existing-evidence-covers-watermark-removal
```

For quality-first production, use the clean-plate backend and enable the strict
policy only after the private canary passes for every configured account:

```dotenv
VIDEO_INPAINTING_BACKEND=clean_plate_local
SOURCE_WATERMARK_QUALITY_PROFILE=strict
SOURCE_WATERMARK_SELECTED_WINDOW_FIRST=true
```

Strict mode fails the candidate instead of accepting invented fill,
cross-shot donors, moving-subject contact, residual mark frames, boundary seams,
temporal flicker, fewer than ten donor observations for any repaired pixel, an
opaque replacement plate, a cleanup crop, another repair backend, incomplete
independent QA evidence, or automatic approval. The selected source window is
scanned first; unused footage is scanned only after a hit, when wider evidence
is needed to shift or trim safely. Successful clean-plate repairs carry a hashed
QA record into Telegram with donor provenance and all preservation checks. The
review also receives bounded before/repaired/amplified-difference contact sheets;
their hashes are approval-bound and the local PNGs are removed after the review
settles. The final template rescan still runs against the exact size-fitted bytes
sent for approval.

Detection itself asks "is this THAT creator's wordmark?" and matches a stored
mask of the mark, so nothing happens until the operator captures one template
per source account, from a clip where the mark is fully drawn:

```bash
.venv/bin/python manage_watermark_templates.py capture --account <handle> \
  --video <clip.mp4> --timestamp <seconds> --box X:Y:W:H
```

Run it once with `--dry-run` to read the printed row profile and pick `--box`.
The command installs `<handle>.wmtemplate.pgm` in `SOURCE_WATERMARK_TEMPLATE_DIR`
and writes a `.preview.png` beside it. Open that preview and confirm it shows
only the creator's mark; anything else left in it, court paint or a scoreboard,
is matched as if it were part of the mark. The captured marks are the source
creators' own graphics, so the directory is gitignored, and neither a template
nor a preview is ever committed. An account with no installed template is never
scanned and never edited.

Use repeated `--phase-timestamp` values for a wipe, cursor, or other animated
mark whose visible shape changes; capture installs one independently matched
variant per phase. Use `--local-contrast` only for a verified dim or
polarity-inverting mark. That installs a separate `.wmcontrast.pgm` template and
does not weaken the normal bright-mask detector. Always-on marks retain the
separate `--persistent` / `.wmpersist.pgm` path. Every added variant needs a
marked canary control and a clean negative from the same account.

Cleanup outcomes are tracked per account and exact repair-policy fingerprint.
Three consecutive mechanical failures, or two consecutive reviewer reports
that a repaired video still contains the source mark, quarantine automatic
cleanup for seven days by default. A changed, re-canary-tested repair policy
starts a separate record; `operations.py status` reports active quarantines.
These values are configurable with the `SOURCE_WATERMARK_QUARANTINE_*`
settings.

Production deployments can additionally require a private watermark canary
inventory. Keep at least one 30-45 second `full` fixture to exercise cold
detection, real repair, Remotion, final media validation, and a clean output
rescan. Every templated account in `SOURCE_WATERMARK_CLEANUP_ACCOUNTS` must have
at least one marked `full`/`detection` fixture and one verified-clean `negative`
fixture; otherwise the canary fails before rendering. Add marked controls for
each additional watermark variant. Fixtures are immutable,
hash-bound, owner-only, and never committed. `watermark_canary.py inventory`
lists sanitized coverage; `remove` refuses to delete the final full-path
fixture. Once `SOURCE_WATERMARK_CANARY_ENABLED=true`, every LaunchAgent install
or restart must pass the whole inventory against the current repair-policy
fingerprint before the running service is touched. See [docs/go-live.md](docs/go-live.md).

The VSR adapter extracts only the configured watermark crop and temporal
context, writes a timed manual mask, invokes `python -m backend.processor`, and
composites the repaired crop back into the original timeline. It never enables
itself from a missing checkout, never publishes after a timeout or malformed
output, and falls back to the existing clean-source window plan. Verify it with:

```bash
.venv/bin/python -m pytest -q tests/test_vsr_local_inpainting.py
```

See [docs/go-live.md](docs/go-live.md) for the staged mock-to-live procedure and
[.env.example](.env.example) for safe configuration defaults.

For a disposable staging file, start from
[.env.staging.example](.env.staging.example). Production must start from
[.env.production.example](.env.production.example): `ENVIRONMENT=production`
fails closed unless every service mock is disabled. Keep `ALLOW_PUBLIC_POSTS=false`
and the private destination settings until a separate public-post review is
complete. These files contain no credentials; copy one to `.env` only after
filling its required secrets locally.

## Claude API instead of Ollama

The strategist, the metadata optimizer and the vision gate can call the Claude
API instead of local Ollama. Ollama stays the default and its code path is kept,
so switching either way is one `.env` line:

```bash
LLM_PROVIDER=anthropic            # strategist + optimizer: claude-sonnet-5-5
SOURCE_VISION_PROVIDER=anthropic  # vision gate: claude-haiku-5-5
ANTHROPIC_MONTHLY_BUDGET_USD=90
ANTHROPIC_DAILY_BUDGET_USD=5
ANTHROPIC_RUN_BUDGET_USD=1.50
```

The key is never put in `.env` or the environment; preflight refuses it there.
It lives in the macOS login Keychain:

```bash
.venv/bin/python manage_anthropic_key.py set      # prints the command to run yourself
.venv/bin/python manage_anthropic_key.py status   # present/absent and last 4 only
```

Every request reserves its worst-case cost in `runs/api_spend.sqlite` before it
is sent and settles from the response's usage. The monthly, daily and per-run
limits are hard gates in UTC; the scheduler will not start a run that cannot
fit, and alerts go out at 50%, 80% and 95% of the month. Check spend with
`.venv/bin/python manage_api_spend.py status`; `operations.py status`, the
dashboard and the weekly digest show the same figures. The limits of Keychain
storage and how the cap is computed are in
[docs/field-notes.md](docs/field-notes.md).

## Unattended approval flow

`supervisor.py` closes the manual gap between scheduled discovery and Telegram.
Each authorized cycle receives a unique LangGraph thread, runs through the
budget-aware scheduler, and automatically starts `approval_worker.py` only when
the pipeline succeeds. Cadence skips produce no approval message. The supervisor
cannot approve a post: an allowed Telegram user must still press Approve or
Reject before the graph can publish.

Telegram messages use three stable headings: `[APPROVAL]` when a decision is
needed, `[ERROR]` when something broke, and `[PIPELINE UPDATE]` for progress or a
terminal result. Progress edits the existing review card instead of adding chat
messages. Identical operational alerts within
`TELEGRAM_NOTIFICATION_GROUP_WINDOW_SECONDS` edit their first message with an
occurrence count; after the window, an unresolved condition can alert again.
Routine cadence and posting-window skips remain silent.

### Phone quality feedback

A review arrives as one reply group: the video, which carries the buttons and a
short preview, followed by its full post details. Tap **Add feedback** under the
video, or reply to the details message. Describe the problems in normal language,
then tap **Reject**. The bot confirms the fixed quality categories it recognized
and sends a completion update to the same chat. Feedback text by itself can never
approve or publish a video.

**Reject** then asks why. Every reason offered has a repair behind it, and the
button you press is authoritative rather than inferred from your words, so a
note mentioning the watermark cannot be read as a complaint about length.
Choosing **Other** stores the note and ends the run, which is what every
rejection used to do.

The first review card also exposes the two highest-frequency repairs directly:
**Revise metadata**, and **Use backup** when another qualified source is already
available. These shortcuts disappear on the final round, when no further repair
can be performed. The full reason menu remains behind **Reject**.

What each reason costs differs, and the cheap ones are the common ones:

- **Bad title/caption** and **Weak hook** regenerate text against the render you
  already have. No GPU time, back in seconds. The hook only qualifies while
  `RENDER_BURN_HOOK_TEXT` is off, which is the default — the hook reaches the
  audience through the title rather than the frame.
- **Too long** trims the existing clips by arithmetic, and **Watermark visible**
  re-renders the same plan through the inpainting path. Both rebuild the video.
- **Wrong moment** sends the clip back to the strategist for a different cut,
  pinned to the same footage. **Wrong clip** does the opposite: it retires that
  source for the rest of the run and tries the next already-analysed candidate,
  because re-cutting footage you called boring cannot fix it.

Revisions return to the same chat leading with what changed — `38s to 31s` — so
you can judge whether it understood before watching anything. Each video gets two
revision rounds; the third rejection is terminal, and on the last round no reason
is asked for because nothing could act on it. Set `REVISION_MAX_ROUNDS=0` to
restore plain terminal rejection.

Two things a revision will never do. It will not reach you unchanged: what came
back is compared against what you were shown, and if nothing moved the run ends
saying the note could not be applied. And it will not render past the daily
ceiling — each rebuilding round is charged to `RUN_BUDGET_MAX_DAILY_RENDERS`
before it starts, and a spent day records the rejection without revising.

Sanitized feedback is kept in a private local SQLite database. Later runs use only
fixed categories, plus a small capped signal from approved source accounts, to
improve source ranking, framing, overlay suppression, hooks, and metadata. Raw
Telegram prose is never inserted into prompts, commands, API URLs, or publish
payloads.

Send `/actions` for the oldest reviews and TikTok Inbox handoffs that still need
a person. Pending TikTok rows include **Published** and **Failed** buttons; the
same decisions can be recorded with `/tiktok_published <id>` and
`/tiktok_failed <id>`. These controls reconcile local state after the creator
checks the mobile app. They never publish a post themselves.

### Niche trend intelligence

After a valid render and before metadata generation, the pipeline runs a bounded
Trend Intelligence agent. It ranks public metadata already present in the
discovery pool and gives Agent 4 sanitized examples of title openings, caption
patterns, recurring hashtags, and short tennis phrases. The profile is advisory:
source facts and rights controls still determine the final metadata, and trend
text is treated as untrusted input.

To supplement the discovery pool with a cached, bounded local YouTube metadata
search, opt in explicitly:

```dotenv
TREND_INTELLIGENCE_ENABLED=true
TREND_INTELLIGENCE_EXTERNAL_SEARCH_ENABLED=true
TREND_INTELLIGENCE_MAX_SAMPLES=24
TREND_INTELLIGENCE_QUERIES=your topic query one|your topic query two
```

This requires `YOUTUBE_DISCOVERY_PROVIDER=yt_dlp`. The external switch is
disabled by default, never downloads trend media, and does not call Apify.

### Post-publication Telegram feedback

The approval worker captures feedback before a decision. In continuous mode,
`supervisor.py` owns the dedicated listener, restarts it if it exits, and writes
its private output to `runs/telegram_feedback_worker.log`:

```bash
.venv/bin/python supervisor.py --interval 3600 --jitter 300 -- \
  --route youtube_to_tiktok --accounts example_creator_b example_creator_d
```

For a one-off run, or when using another process manager, run the listener
directly:

```bash
.venv/bin/python feedback_worker.py
```

Use `supervisor.py --no-feedback-worker` only when an external process manager
already owns that listener. The supervisor never approves or publishes content.

It accepts only replies from the configured reviewer and only when they reply
to a registered review message. Feedback is sanitized, classified, and stored
in the private reviewer-feedback database; it cannot approve or publish a post.

### Automatic startup on macOS

Install the tested YouTube-to-private-TikTok supervisor as a user LaunchAgent:

```bash
.venv/bin/python manage_launch_agent.py install \
  --route youtube_to_tiktok --discovery-mode profiles \
  --accounts example_creator_b example_creator_d
```

For an unattended Linux ARM64 host, follow the guarded Oracle Always Free
runbook in [`deploy/oracle-free/README.md`](deploy/oracle-free/README.md). It
installs a systemd service without enabling or starting it. Publishing is bound
to one machine through `runs/publisher-host.json`: stop the laptop and run
`manage_publisher_host.py handoff` there (it releases publishing and writes the
backup), then `manage_publisher_host.py claim` on the new host.

For scheduled, zero-cost TikTok profile discovery to public YouTube Shorts, use
the rights-cleared profile mode. With `TIKTOK_DISCOVERY_PROVIDER=yt_dlp`, this
never falls back to paid search. Local TikTok search is unsupported, so do not
install this route with `--discovery-mode search`:

```bash
.venv/bin/python manage_launch_agent.py \
  --label com.alcarazattack.pipeline.tiktok-to-youtube \
  install --route tiktok_to_youtube --discovery-mode profiles \
  --accounts example_creator_a example_creator_c --backup-accounts example_creator_e \
  --interval 900 --jitter 60 --no-sidecars
```

Set `SCHEDULER_YOUTUBE_DAILY_POST_GOAL_ENABLED=true` to keep this local route
searching during the configured posting window until one YouTube Short succeeds.
The successful publication ledger stops further attempts for the day; the shared
run budget still caps total attempts, and startup rejects this mode if discovery
could reach a paid provider. This daily goal also requires
`YOUTUBE_PRIVACY_STATUS=public` and `ALLOW_PUBLIC_POSTS=true`.

For the opposite route, set `SCHEDULER_TIKTOK_DAILY_POST_GOAL_ENABLED=true` on
the YouTube-to-TikTok supervisor. It owns the shared sidecars:

```bash
.venv/bin/python manage_launch_agent.py \
  --label com.alcarazattack.pipeline.youtube-to-tiktok \
  install --route youtube_to_tiktok --discovery-mode profiles \
  --accounts example_creator_b example_creator_d \
  --interval 900 --jitter 60
```

#### Primary and backup source accounts

Named-profile discovery has two tiers. `--accounts` is the primary set and is
always used. `--backup-accounts` is a second set that is tried only when the
primaries produce no publishable candidate, and it is tried in the *same* cycle
so a failed primary pass does not waste the run:

```bash
.venv/bin/python manage_launch_agent.py \
  --label com.alcarazattack.pipeline.tiktok-to-youtube \
  install --route tiktok_to_youtube --discovery-mode profiles \
  --accounts example_creator_a example_creator_c \
  --backup-accounts example_creator_e \
  --interval 900 --jitter 60 --no-sidecars
```

`run_pipeline.py` takes the same `--accounts` / `--backup-accounts` pair, and
`manage_launch_agent.py` bakes both into the generated plist, which stays
credential-free.

Rules worth knowing before you configure the tiers:

- Backups are never blended into the primary pool and can never outrank a
  primary; they only replace an empty primary result.
- An account is primary or backup, never both, and both tiers must be unique.
- Backups pass exactly the same gates as primaries: metadata quality, the
  reuse-rights ledger, publish-history dedup, candidate-queue dedup, and the
  negative-verdict rejection cache.
- Preflight runs the same named-profile checks on both tiers
  (`APPROVED_SOURCE_ACCOUNTS` membership plus an active rights grant for the
  route) but acts on them differently. An unusable **primary** fails the run
  before any discovery request starts. An unusable **backup** is *dropped from
  the tier* for that run and reported as a `WARNING:` line in the audited
  preflight log; a backup is optional by construction, so one lapsed grant must
  not take a fully-licensed route dark. A dropped backup is never scraped, and
  the Scout's per-video rights filter would reject its sources anyway.
- If any tier tried this cycle was excluded *only* by the reuse-rights gate, the
  run does **not** escalate to backups and does **not** widen to the free
  YouTube search. A rights rejection must never widen the search.
- Backups apply to profile discovery only, and require a non-empty primary tier.
  Both rules are enforced in `PipelineState`, not only in the CLI, so a
  hand-built state or a checkpoint resume cannot make the backup tier the
  route's only discovery pool.
- The run budget reserves **two** discovery passes whenever backups are
  configured, because the backup tier issues its own `fetch_recent_profiles`
  call and each call starts one charge-capped Apify Actor run. The second pass
  is refunded at settlement when the cycle never reached it.

#### Source age scheduling

Two settings control when a discovered source becomes eligible:

```dotenv
# Hold a source for a week before it can be reposted.
SOURCE_MIN_AGE_DAYS=7
# Let the PRIMARY accounts' back catalogue stay eligible.
PRIMARY_SOURCE_IGNORES_MAX_AGE=true
MAX_SOURCE_AGE_DAYS=90
```

- `SOURCE_MIN_AGE_DAYS` stops the channel reposting a source the moment it
  appears. Held candidates are reported in the scout logs as
  `Held N source(s) younger than X days`.
- `PRIMARY_SOURCE_IGNORES_MAX_AGE` exempts sources whose origin account is one
  of the `--accounts` primaries from `MAX_SOURCE_AGE_DAYS`. Backup-tier and
  search-discovered sources keep the ceiling. Handles are matched
  case-insensitively with a leading `@` ignored.
- `SOURCE_MIN_AGE_DAYS` must be less than `MAX_SOURCE_AGE_DAYS` or startup fails
  closed — the ceiling still applies to the backup tier and to search discovery,
  so an empty window would leave nothing that could ever qualify.
- The same-moment replacement and official-alternative paths are exempt from
  `SOURCE_MIN_AGE_DAYS`. They look for official footage of a moment a branded
  source just posted, so the material is routinely brand new and holding it
  would disable clean-source substitution outright. Nothing is reposted from the
  creator on those paths, so the copycat-avoidance schedule does not apply.
  (Same-moment verification additionally lifts the ceiling; the
  official-alternative path keeps it.)
- A source is never reposted to the same destination twice. The publish ledger
  holds `UNIQUE (source_platform, source_key, destination_platform)` on disk and
  the Scout excludes every already-published or already-queued source key before
  selection, so the guarantee survives process restarts and checkpoint resumes.

The legacy TikTok daily goal remains disabled. This graph's TikTok destination
is cross-platform repurposing and is not eligible for Direct Post under TikTok's
current product rules. The supported TikTok path is an Inbox handoff that the
creator completes in the app; it records `drafted` while waiting, then the
handoff worker records `success` only after TikTok reports `PUBLISH_COMPLETE`.
Pending handoffs trigger a Telegram action reminder after 15 minutes, repeat no
more than hourly, and appear as over-SLA after 60 minutes. The reminder timestamp
is stored with the handoff so a supervisor cycle cannot spam the chat.

Enable the approved-candidate queue to prepare videos before that window:

```dotenv
CANDIDATE_QUEUE_ENABLED=true
CANDIDATE_QUEUE_TARGET_DEPTH=2
CANDIDATE_QUEUE_RETENTION_DAYS=7
CANDIDATE_PREPARATION_WINDOW_START=09:00
```

Telegram approval then records a digest-bound checkpoint instead of publishing
immediately. The supervisor retains one primary and one backup per destination.
Queued source identities are excluded from later discovery, so the backup must be
a different source video rather than a duplicate render of the primary.
During the audience window, the queue worker atomically leases the oldest
candidate, revalidates its checkpoint digest, rights grant, and destination
identity, then resumes the existing graph at its approval interrupt. Rejected
videos never enter the queue, expired backups are discarded, and failed leases
remain terminal for reconciliation.

Enable the source-health registry for named TikTok profiles:

```dotenv
SOURCE_REGISTRY_ENABLED=true
SOURCE_REGISTRY_PROBE_INTERVAL_SECONDS=21600
SOURCE_REGISTRY_UNAVAILABLE_RETRY_SECONDS=21600
SOURCE_REGISTRY_BLOCKED_RETRY_SECONDS=3600
SOURCE_REGISTRY_IRRELEVANT_RETRY_SECONDS=86400
```

The supervisor probes profiles through the free local TikTok discovery adapter,
quarantines unavailable or non-tennis profiles with bounded retry backoff (a
flat hour when TikTok bot-checks the host rather than the profile), and
lets the scheduler resolve healthy sources on every cycle. This registry never
grants rights. New accounts still require `APPROVED_SOURCE_ACCOUNTS` membership
and an active rights-ledger grant:

```bash
.venv/bin/python manage_sources.py add account_handle
.venv/bin/python manage_sources.py list
.venv/bin/python manage_sources.py disable account_handle
```

Run free, metadata-only prospect discovery separately from authorization:

```bash
.venv/bin/python manage_sources.py discover
.venv/bin/python manage_sources.py prospects
```

The bounded default prospect set comes from TikTok's published ATP partnership
and tennis-account guidance. Prospect records contain only profile-level counts,
safe reason codes, and timestamps. Discovery never edits `.env`, creates a rights
grant, enables a disabled source, downloads media, or bypasses the ledger. A
relevant prospect is promoted into the runtime source registry only when its
exact handle is already in `APPROVED_SOURCE_ACCOUNTS` and an active grant covers
TikTok-to-YouTube publication for the configured territory.

The supervisor runs the same prospect refresh automatically. Each profile is
probed at most once per configured interval, newly authorized relevant profiles
are promoted before candidate preparation in that cycle, and profiles with three
consecutive irrelevant samples leave the refresh rotation while remaining in the
audit table. Relevant profiles blocked by missing rights and newly promoted
profiles produce bounded Telegram notices.

```dotenv
SOURCE_PROSPECT_REFRESH_ENABLED=true
SOURCE_PROSPECT_REFRESH_INTERVAL_SECONDS=86400
SOURCE_PROSPECT_ALERTS_ENABLED=true
```

For unattended YouTube publication, the supervisor also maintains a secret-free
OAuth health verdict. It periodically verifies known scopes and the immutable
destination channel, while the publisher continues to revalidate channel identity
immediately before upload. Tokens and provider response bodies are never written
to the health cache. Allowlisted OAuth codes such as `invalid_grant` remain
visible, and operator-owned failures are probed hourly until the token revision
changes instead of hitting the provider every cycle. This does not reveal
whether Google still has the consent
screen in Testing or whether Google verified the scopes. Keep the operator
attestations separate: `YOUTUBE_OAUTH_CONSENT_IN_PRODUCTION=true` only after the
audience is published, `YOUTUBE_OAUTH_SCOPE_VERIFICATION_COMPLETE=true` only
after Google approves the exact active scopes, and
`YOUTUBE_OAUTH_PERSONAL_USE_ONLY=true` only while access is limited to the owner
or personally known users. Personal use suppresses an inapplicable verification
action; it never reports the scopes as approved. See
[`docs/google-oauth-verification.md`](docs/google-oauth-verification.md).

TikTok Direct Post is disabled in route preflight because this product
repurposes cross-platform sources. The operations snapshot reports either the
supported Inbox-completion action or the Direct Post product-policy blocker; an
audit flag alone cannot clear it.

Run the isolated queue canary and inspect the local operations projection:

```bash
.venv/bin/python operations.py canary queue
.venv/bin/python operations.py status
.venv/bin/python operations.py serve --bind 127.0.0.1 --port 8787
```

The snapshot also reports the healthy-source target and recovery action, the
private original-analysis canary count toward its ten-review gate, stable render
failure codes, and the active experiment's measurement mode. Original-analysis
progress remains private and human-gated:

```bash
.venv/bin/python prepare_original_analysis.py program-status \
  --root runs/original-analysis --target 10
.venv/bin/python manage_creative_experiment.py status
```

An experiment can use `--measurement-mode manual_review` when platform-derived
metrics are unavailable. Reviews are entered explicitly with `record-review`;
this mode does not publish an artifact or infer platform metrics.

The projection separates a running process from a route that can publish. It
includes consecutive route failures, last productive cycle, last confirmed
YouTube publish, Telegram polling health, stale reviews, queue blockers, backup
freshness/key co-location, a compact action center, TikTok handoff age/SLA,
rolling render success and p95 targets, and the current creative experiment.
Metadata fallback counts are scoped to the current optimizer release, so an old
policy cannot keep a repaired deployment in alert. Render telemetry also reports
per-phase p95 values and the slowest measured phase; retry timings are summed
before storage. When the queue is short, its blocker names the latest safe
discovery reason after OAuth has been ruled out.
Render outcomes are stored for 30 days and feed a capped source-account
reliability adjustment only after three production attempts; mock and local test
runs cannot influence source ranking.

Set `OPERATIONS_DASHBOARD_ENABLED=true` to let the continuous macOS supervisor
manage the dashboard at `http://127.0.0.1:8787`. The HTTP surface takes no input
that changes pipeline state: it rejects non-loopback binding and untrusted Host
headers, exposes only allowlisted counters and fixed health labels, and no
request creates, updates, or deletes a pipeline record.

It is not a read-only database client, though. It opens the same private ledgers
the workers write, over ordinary read-write connections. Most of those ledgers
now carry a schema-version marker, so the migration DDL a request used to
re-issue every time is skipped once the marker is current; a request that finds a
stale marker still performs that one-time migration. Treat the dashboard as safe
to poll, not as an isolated reader.

The installer runs route preflight first, writes no credentials to the plist,
starts the supervisor at login, restarts it after crashes, and keeps launch and
feedback logs private under `runs/`. Check or restart it with:

```bash
.venv/bin/python manage_launch_agent.py status
.venv/bin/python manage_launch_agent.py restart
```

Deployment verification now refuses an incomplete or lock-divergent Remotion
install. Synchronize it only while no render holds the shared lock, then verify:

```bash
.venv/bin/python manage_remotion_runtime.py sync
.venv/bin/python manage_remotion_runtime.py check
```

The sync stages `npm ci` from `watermark/package-lock.json`, validates every
declared runtime package, and atomically swaps `node_modules` with rollback on a
failed validation.

Scheduled publication is restricted to a local audience-activity window.
Without the candidate queue it also gates discovery; with the queue enabled,
preparation starts at `CANDIDATE_PREPARATION_WINDOW_START` while publication
still waits for this window. Telegram approval remains mandatory:

```dotenv
SCHEDULER_POSTING_WINDOW_ENABLED=true
SCHEDULER_TIMEZONE=Asia/Nicosia
SCHEDULER_POSTING_WINDOW_START=17:00
SCHEDULER_POSTING_WINDOW_END=20:00
```

Use an IANA timezone so daylight-saving changes are automatic. Outside the
window the local scheduler exits before scraping, rendering, or reserving budget.
Recheck YouTube Studio's Audience heatmap periodically because it reflects only
the latest 28 days and its pattern can change.

### Owned-post performance learning

`performance_worker.py` collects bounded 24-hour and 72-hour metrics for Shorts
published by this pipeline. It batches public video statistics, requests
read-only watch-time and retention metrics for the authenticated channel, and
stores immutable snapshots in a private SQLite ledger. After at least three
mature observations, small source-account tie-breakers and aggregate title/edit
guidance reach the strategist and optimizer. They cannot bypass rights,
media-quality, or human-approval gates.

Collection and derived reporting are separate controls. Raw API-provided counts
may be collected while `YOUTUBE_DERIVED_METRICS_COMPLIANCE_ACCEPTED=false`, but
ratios, scores, rankings, experiment winners, and learned guidance stay
suppressed. Set that attestation true only after Google accepts the applicable
YouTube Data API Analytics and Reporting Additional Policy. Every enabled
derived value is labelled as independently calculated and not supplied by
YouTube.

Reauthorize once with the default scopes, set
`YOUTUBE_PERFORMANCE_ENABLED=true`, and restart the LaunchAgent. The supervisor
runs collection as a best-effort sidecar; its failure never blocks a post.

An opt-in creative experiment compares the normal highlight with one grounded
mid-edit analysis callout. Assignment is deterministic per source and experiment
ID, only applies to YouTube, and never changes after publication. The callout is
placed in a safe gap outside the opening, channel mark, and subscribe cue. A
winner is withheld until each variant has ten settled 72-hour posts; subscriber
conversion is the decision metric and average view percentage is the guardrail.

```dotenv
YOUTUBE_PERFORMANCE_ENABLED=true
YOUTUBE_DERIVED_METRICS_COMPLIANCE_ACCEPTED=false
YOUTUBE_TRANSFORMATIVE_ANALYSIS_REQUIRED=true
CREATIVE_EXPERIMENT_ENABLED=true
CREATIVE_EXPERIMENT_ID=analysis-edit-v1
CREATIVE_ANALYSIS_VARIANT_SHARE=0.5
CREATIVE_EXPERIMENT_MINIMUM_POSTS_PER_VARIANT=10
CREATIVE_SUBSCRIBER_CONVERSION_TARGET=0.0006
CREATIVE_RETENTION_GUARDRAIL=0.75
```

Change only the experiment ID when the creative treatment itself changes. Do
not enable the experiment until YouTube performance collection is healthy;
settings validation rejects that unmeasurable combination.

The same sidecar performs a recurring authorization and stored-video existence
check and enforces the active 30-day or conditional 36-month retention window.
Audit it locally with `youtube_data_lifecycle.py audit`. The destructive
`revoke-and-delete` command requires the exact confirmation token printed by its
help and removes both the Google grant and local YouTube performance data.

### Encrypted private-state backups

Runtime databases, OAuth tokens, and `.env` credentials remain outside Git.
Create an authenticated AES-256-GCM snapshot with:

```bash
.venv/bin/python backup_private_state.py init-key
.venv/bin/python backup_private_state.py create
```

The command snapshots live SQLite databases through SQLite's backup API and
immediately verifies the encrypted archive, leaving a private freshness receipt
for Operations. Keep a separate copy of the key and
the encrypted archive in different trusted locations. The manifest records the
runtime and dependency fingerprints; extraction runs a full SQLite integrity
check. Follow `docs/warm-recovery.md` for the quarterly recovery exercise.
Recovery and verification
instructions are in [`docs/private-backups.md`](docs/private-backups.md).

To unload the service and remove only its generated plist, preserving all run
data and logs:

```bash
.venv/bin/python manage_launch_agent.py uninstall
```
