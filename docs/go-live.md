---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Going live safely

> Note: examples in this document come from the tennis version (AlcarazAttackPipeline) that Six Star was adapted from.

The pipeline supports two routes:

- `youtube_to_tiktok`: profile discovery from named YouTube channels.
- `tiktok_to_youtube`: profile discovery from named TikTok accounts. Local
  TikTok search is unsupported; paid search must be configured and funded
  explicitly before it can be selected.

Every run performs a route-aware preflight before discovery. Paid scraping is
single-launch, result-capped, charge-capped, cached for six hours, and limited to
one concurrent Actor run by default. Keep every public side effect mocked until
the preceding rung has passed repeatedly.

## Commands

YouTube profiles to TikTok:

```bash
.venv/bin/python run_pipeline.py --route youtube_to_tiktok \
  --accounts example_creator_b example_creator_d --thread-id canary-youtube
.venv/bin/python approval_worker.py --thread-id canary-youtube
```

TikTok profiles to YouTube:

```bash
.venv/bin/python run_pipeline.py --route tiktok_to_youtube \
  --discovery-mode profiles --accounts example_creator_a example_creator_c \
  --thread-id canary-tiktok
.venv/bin/python approval_worker.py --thread-id canary-tiktok
```

## Unattended supervisor

Validate the exact scheduler and approval-worker commands without starting a
child process or spending scraper credit:

```bash
.venv/bin/python supervisor.py --dry-run -- \
  --route youtube_to_tiktok --accounts example_creator_b example_creator_d
```

Run one complete supervised cycle. Discovery, rendering, and Telegram delivery
start automatically; publication still requires an authorized button press:

```bash
.venv/bin/python supervisor.py --once -- \
  --route youtube_to_tiktok --accounts example_creator_b example_creator_d
```

After repeated private canaries, keep it running on the configured cadence:

```bash
.venv/bin/python supervisor.py --interval 3600 --jitter 300 -- \
  --route youtube_to_tiktok --accounts example_creator_b example_creator_d
```

Keep that terminal process running. Every cycle gets a fresh thread ID; a
cadence or budget skip sends no approval request. When `MOCK_SCRAPER=false`, an
authorized cycle may spend up to the configured Apify per-run ceiling. The
supervisor also owns the post-publication Telegram feedback listener in this
continuous mode and restarts it if it exits. Its private combined output is
written to `runs/telegram_feedback_worker.log`. Pass `--no-feedback-worker` only
when a separate process manager owns that listener. The supervisor never bypasses
daily budgets, reuse rights, private-first publishing, or Telegram approval.

For an analytics-based schedule, configure a local audience window before
starting the supervisor:

```dotenv
SCHEDULER_POSTING_WINDOW_ENABLED=true
SCHEDULER_TIMEZONE=Asia/Nicosia
SCHEDULER_POSTING_WINDOW_START=17:00
SCHEDULER_POSTING_WINDOW_END=20:00
```

The pre-gate uses timezone database rules, including daylight-saving changes.
Checks outside the window do not call a scraper, renderer, LLM, or publisher.
This schedules preparation and Telegram review around the audience peak; it
does not bypass the creator-facing approval required before publication.

For configuration, use `.env.staging.example` while validating live integrations
with private outputs. Use `.env.production.example` only after the staging rung
is repeatable. Production settings fail closed unless `ENVIRONMENT=production`
and every service mock is disabled; public posting remains disabled by default.
Neither template contains credentials:

```bash
cp .env.staging.example .env
# Fill the local secrets, then run the staged checks below.
```

Do not copy the production template into an active deployment until all required
OAuth, Telegram, scraper, rights-ledger, and local worker settings have been
verified.

Before merging or deploying a change, classify it and run the render error-budget
guard against production state:

```bash
.venv/bin/python release_guard.py --change-class feature
```

When the render SLO is missed, feature changes stop. Reliability, security,
compliance, observability, and emergency changes remain allowed so the system can
recover. A collecting sample permits work but is not evidence that rendering is
stable.

### macOS login service

After the continuous supervisor command passes locally, install it as a
credential-free user LaunchAgent:

```bash
.venv/bin/python manage_launch_agent.py install \
  --route youtube_to_tiktok --discovery-mode profiles \
  --accounts example_creator_b example_creator_d
.venv/bin/python manage_launch_agent.py status
```

Install the named-profile TikTok-to-YouTube route under its own label. The
secondary route must not own shared sidecars:

```bash
.venv/bin/python manage_launch_agent.py \
  --label com.alcarazattack.pipeline.tiktok-to-youtube \
  install --route tiktok_to_youtube --discovery-mode profiles \
  --accounts example_creator_a example_creator_c --backup-accounts example_creator_e \
  --interval 900 --jitter 60 --no-sidecars
```

The installer rejects either production label when it is paired with the wrong
route. It also refuses a profile-mode install without explicit accounts. Under
the current zero-dollar scraper budget, do not use TikTok search mode.

The installer reruns the exact route preflight, loads the service into the
current macOS GUI session, and configures crash restart. Credentials remain in
the local `0600` `.env`; the plist contains only fixed executable paths and
route arguments. Standard output, standard error, and feedback-listener logs
remain under the ignored `runs/` directory with private permissions.

The service starts when this user logs in, not before login. Keep Ollama
available at login when local text or vision agents are live.

That login requirement is also the outage this cannot report: a Mac that
reboots into the FileVault unlock screen runs nothing and says nothing. Set
`UPTIME_PING_BASE_URL` to an external monitor and each agent beats to its own
check once per cycle, named after the last component of its label, so the
monitor alerts when the beats stop. Give each check about an hour of grace: a
cycle may legitimately run 20 minutes against `REMOTION_RENDER_TIMEOUT_SECONDS`
before the next beat lands. Only the slug reaches the plist; the tokenised URL
stays in the `0600` `.env`. Restart or remove
the service without deleting run history:

```bash
.venv/bin/python manage_launch_agent.py restart
.venv/bin/python manage_launch_agent.py uninstall
```

## Rung 1: Telegram only

Copy `.env.example` to `.env`, fill in the three Telegram values, and leave the
other services mocked:

```dotenv
MOCK_MODE=true
MOCK_TELEGRAM=false
TELEGRAM_BOT_TOKEN=...
TELEGRAM_CHAT_ID=...
TELEGRAM_ALLOWED_USER_IDS=...
```

The worker sends the actual rendered bytes, carrying the Approve / Reject / Add
feedback keyboard, plus a reply to that message containing the full title,
caption, hashtags, and destination settings. The resume is bound to SHA-256
fingerprints of both the video and those exact post details. Files too large for
an in-chat review fail closed.

For quality feedback, reply to the exact details message or tap **Add feedback**,
write what is wrong, and then tap **Reject**. The bot records the feedback and
confirms the recognized categories. Tap **Approve** only when the exact video and
post details are acceptable. Telegram text alone never resumes publishing.

## Rung 2: Local text models

No OpenAI key is required. Start Ollama and enable the two text agents:

```bash
ollama serve
ollama pull qwen2.5:7b
```

```dotenv
MOCK_STRATEGIST=false
MOCK_OPTIMIZER=false
LLM_PROVIDER=ollama
OLLAMA_MODEL=qwen2.5:7b
```

The LLM chooses only a short grounded hook. Clip timing is deterministic, which
keeps the prompt and local generation small and prevents malformed timelines.

## Rung 3: Discovery and local rendering

```dotenv
MOCK_SCRAPER=false
MOCK_RENDERER=false
SCRAPER_PROVIDER=apify
# Free YouTube profile discovery; no Apify request can occur on this route.
YOUTUBE_DISCOVERY_PROVIDER=yt_dlp
YOUTUBE_APIFY_FALLBACK_ENABLED=false
YOUTUBE_LOCAL_MAX_ITEMS=20
YOUTUBE_LOCAL_DISCOVERY_CONCURRENCY=2
YOUTUBE_SEARCH_FALLBACK_ENABLED=true
YOUTUBE_SEARCH_MAX_RESULTS_PER_QUERY=6
YOUTUBE_SEARCH_APPEND_CURRENT_YEAR=true
YOUTUBE_SEARCH_TOURNAMENT_CONTEXT_ENABLED=true
YOUTUBE_SEARCH_TOURNAMENT_OVERRIDE=
YOUTUBE_SEARCH_TOURNAMENT_OVERRIDE_YEAR=
YOUTUBE_SEARCH_TOURNAMENT_OVERRIDE_EXPIRES_AT=
YOUTUBE_SEARCH_TOURNAMENT_GRACE_DAYS=7
YOUTUBE_SEARCH_MAX_TOTAL_RESULTS=12
# Optional review allowlist. Live publication still requires the rights ledger.
YOUTUBE_SEARCH_ALLOWED_ACCOUNTS=
# SCRAPER_API_KEY is still required for TikTok discovery.
SCRAPER_API_KEY=...
APIFY_MAX_ITEMS=5
APIFY_MAX_TOTAL_CHARGE_USD=0.05
MIN_SOURCE_VIEW_COUNT=50000
SOURCE_ANALYSIS_CANDIDATE_LIMIT=10
SOURCE_VISION_CANDIDATE_LIMIT=3
SOURCE_SEGMENT_MINING_ENABLED=true
SOURCE_SEGMENT_MAX_DURATION_SECONDS=720
SOURCE_SEGMENT_TARGET_DURATION_SECONDS=36
SOURCE_SEGMENT_SCAN_STRIDE_SECONDS=3
SOURCE_SEGMENT_CANDIDATE_LIMIT=2
SOURCE_SEGMENT_VISUAL_CANDIDATE_COUNT=2
SOURCE_VISION_FRAME_COUNT=8
```

Scout reads and privately caches only a bounded metadata projection from the
latest YouTube Shorts. It filters for current, high-engagement point/rally/match
footage, downloads only the strongest metadata candidates, then uses
ffprobe/FFmpeg to reject low
resolution, wrong duration, low frame rate, black footage, and weak motion. The
renderer preserves a complete 20–45 second action window, prefers 30–45 seconds,
uses `object-fit: contain`, and letterboxes horizontal footage instead of zooming
away the court. `SOURCE_SHORT_EDIT_RESCUE_ENABLED=true` admits the 20–30 second
tier without padding or replay while ranking every known 30–45 second source
ahead of it; all existing rights, quality, vision, and approval gates still
apply.
Ranking/countdown edits, persistent decorative text, obstructive graphics, and
ambiguous square/3:4/4:5 social crops are rejected rather than copied into a new
post. No watermark is added. Optional generated titles are neutral white-on-black
and disappear after 1.25 seconds; clip labels are capped at 1.5 seconds.

With segment mining enabled, the normal 90-second source cap remains the fast
path while sources up to the separate 720-second ceiling can enter bounded local
analysis. FFmpeg scans each source once for motion and one-second audio energy,
then ranks overlapping 36-second windows. Sustained play and a late crowd/action
payoff are rewarded; isolated cut spikes are penalized. The strongest two
non-overlapping survivors split the same eight-frame budget in one local vision
request. If the preferred window is cropped, obstructed, watermarked, or missing
a complete point, a fully assessed safe alternate can replace it. Black intros
outside the selected window do not contaminate its score. The selected timestamps
remain subject to every existing rejection gate. Keep the maximum and candidate
count bounded because longer media increases local download, disk, and CPU time
even though it consumes no API credits.

When the configured profiles produce no clip that survives those gates, the
optional YouTube fallback runs up to three operator-controlled searches with
hard per-query and total result caps. It uses local `yt-dlp`, never Apify, and
adds the current UTC year plus one locally resolved marquee-tournament label to
season-neutral queries before deduplicating profile results. Recently completed
events remain eligible for seven days because final highlights often arrive
after the trophy ceremony. Set `YOUTUBE_SEARCH_TOURNAMENT_OVERRIDE` when the
annual schedule shifts; the override is validated as plain search text and never
used as a URL or command. Overrides require a season year and timezone-aware
expiry, and changing one requires restarting the process because settings are
cached. Unsupported calendar seasons safely fall back to year-only queries. The
same analyzer instance and
vision allowance are shared across both pools. If live candidates are excluded
only because reuse rights are missing, search is not used to route around that
failure.

For stronger semantic filtering, install the optional local vision model:

```bash
ollama pull qwen2.5vl:3b
```

```dotenv
SOURCE_VISION_ENABLED=true
SOURCE_VISION_REQUIRED=true
SOURCE_VISION_MODEL=qwen2.5vl:3b
SOURCE_VISION_MIN_VERTICAL_FIT_SCORE=7
```

This rejects talking heads, slideshows, non-point footage, obstructive text, and
foreign social watermarks using sampled local frames. It costs no API credits but
uses additional disk, memory, and compute.

### Source watermarks

The pipeline never erases, inpaints, blurs or covers another creator's mark. When
the detector finds a known creator mark in the selected window, the renderer
moves the edit onto footage the mark never covered, trims to a shorter clean
window, or (only under an explicit rights grant) frames a mark sitting at one
edge out by cropping. If none of those works the render fails closed and the next
candidate goes through.

## Rung 4: One authorized live destination

Live publishing is deliberately locked behind all of these controls:

```dotenv
MOCK_PUBLISHER=false
SOURCE_RIGHTS_CONFIRMED=true
APPROVED_SOURCE_ACCOUNTS=account_with_documented_permission
DESTINATION_TERRITORY=cyprus
ALLOW_PUBLIC_POSTS=false
```

Add the matching, time-bounded permission to the private rights ledger. The
grant must explicitly cover the destination platform, territory, derivative
editing, commercial use, audio, and graphics; the command refuses incomplete
records.

Then configure exactly one destination:

```dotenv
YOUTUBE_ACCESS_TOKEN=...
```

or:

```dotenv
TIKTOK_CLIENT_KEY=...
TIKTOK_CLIENT_SECRET=...
TIKTOK_OAUTH_REDIRECT_URI=http://127.0.0.1:3455/callback/
OAUTH_REFRESH_ENABLED=true
TIKTOK_PUBLISH_ENABLED=true
TIKTOK_DRAFT_ROUTE_ENABLED=true
TIKTOK_PRIVACY_LEVEL=SELF_ONLY
```

For YouTube, `.venv/bin/python authorize_youtube.py` requests upload, channel
read-only, and Analytics read-only access by default. The read-only scopes power
the optional owned-post learning loop and do not grant monetary-report access.
Before unattended use, publish the Google OAuth consent screen to Production,
reauthorize once, and only then set
`YOUTUBE_OAUTH_CONSENT_IN_PRODUCTION=true`. Token health cannot infer the
consent-screen state. Scope verification is separate. For the current
single-operator app, set `YOUTUBE_OAUTH_PERSONAL_USE_ONLY=true` and keep
`YOUTUBE_OAUTH_SCOPE_VERIFICATION_COMPLETE=false`; Google does not review
Production personal-use apps, so a new interactive authorization retains the
warning. Follow `docs/google-oauth-verification.md` before changing either
attestation or expanding to external users.
After authorization succeeds, enable it with:

```dotenv
YOUTUBE_PERFORMANCE_ENABLED=true
YOUTUBE_DERIVED_METRICS_COMPLIANCE_ACCEPTED=false
YOUTUBE_TRANSFORMATIVE_ANALYSIS_REQUIRED=true
CREATIVE_EXPERIMENT_ENABLED=true
YOUTUBE_PERFORMANCE_LEDGER_PATH=runs/youtube_performance.sqlite
YOUTUBE_DATA_LIFECYCLE_INTERVAL_DAYS=30
YOUTUBE_PERFORMANCE_POLL_INTERVAL_SECONDS=3600
YOUTUBE_PERFORMANCE_MAX_ITEMS_PER_POLL=20
```

The supervisor checks local state on each cycle but contacts Google only when a
pipeline-published Short is inside its 24-hour or 72-hour observation window.
Collection failures alert through Telegram and never block discovery, approval,
or publication.

Do not set `YOUTUBE_DERIVED_METRICS_COMPLIANCE_ACCEPTED=true` from an internal
review. Google must accept the applicable Additional Policy first. Until then,
the ledger keeps raw provider values and the product suppresses all calculated
ratios, rankings, winners, and performance-derived guidance.

For TikTok, add Login Kit for Desktop and the Content Posting API to the
developer app, request the `video.publish` scope, and register the redirect URI
above exactly. Leave `OAUTH_REFRESH_ENABLED=false` for the first authorization,
run `.venv/bin/python authorize_tiktok.py`, approve the account in the browser,
then set `OAUTH_REFRESH_ENABLED=true`. The command uses PKCE and stores the
access and refresh tokens in the private `0600` token store; do not paste those
tokens into `.env`.

Keep the first authorized post private for a new destination. Public visibility
additionally requires `ALLOW_PUBLIC_POSTS=true`. TikTok Direct Post remains
blocked for this cross-platform repurposing product regardless of audit flags;
the configured Inbox route leaves caption, privacy, disclosure, and publication
to the creator in TikTok. A separate creator-original product would need its own
review UI and Content Posting API audit. Only an established, separately
verified destination may set
`PUBLISHER_REQUIRE_PRIVATE_FIRST_POST=false`. Commercial-content and brand
toggles, plus the `is_aigc` declaration on any future eligible Direct Post,
must truthfully match the exact post and are included in the approval digest.

Only list accounts for which you have documented permission covering the video,
audio, commentary, graphics, territory, and redistribution. Approval does not
create those rights. The configured SQLite paths are migrated into marked,
application-owned private directories beneath `runs/`; the publish ledger
prevents the same source or rendered bytes from being published twice to one
destination and forces manual reconciliation only after an upload may actually
have started.

## Operational notes

- Audit events are redacted, size-bounded, rotated, and retained for 30 days by
  default in a marked private audit directory. Full current state is kept once
  per thread.
- Source downloads and scraper results are private local TTL caches under
  `runs/.cache/`; probing and rendering share the same acquired file.
- Remotion reuses a persistent bundle cache and serializes bundle writes across
  processes. Output is validated as a decodable 1080x1920, 20–45 second video
  with audio before approval.
- YouTube profile discovery and TikTok/YouTube media extraction use unofficial
  `yt-dlp` with bounded, shell-free subprocesses. Discovery accepts only plain
  ASCII YouTube handles and stores no signed extractor media URLs. Platform
  changes can still require a pinned dependency update.
- Real OAuth publication must be tested by the operator because an automated
  test would create a public post. TikTok also requires an approved app and the
  applicable direct-post scopes. The graph queries current creator permissions,
  shows the account/privacy/interactions at approval, and refuses publication if
  those permissions change before upload.
