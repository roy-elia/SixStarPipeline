---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Alcaraz Attack Pipeline — complete reference

Everything the project is, how it works, what it runs on, what is broken, what is
next, and how to pick it up cold.

Written 2026-09-05 against the trunk at `f4fc321` (301 commits), then reviewed
against `main` at `27a33b7`. The operational corrections described below are in
the accompanying review change. Every production number below was read from
the live ledgers in
`~/AlcarazAttackPipeline/runs/` on 2026-09-05, not copied from an
older document. Treat those numbers and process IDs as a dated snapshot, not
current health; use the commands in section 9 for current state.

---

## Table of contents

1. [What this is](#1-what-this-is)
2. [Current state at a glance](#2-current-state-at-a-glance)
3. [Architecture](#3-architecture)
4. [The graph, node by node](#4-the-graph-node-by-node)
5. [Feature inventory](#5-feature-inventory)
6. [The watermark subsystem](#6-the-watermark-subsystem)
7. [Technology stack](#7-technology-stack)
8. [Codebase map](#8-codebase-map)
9. [Operational surface](#9-operational-surface)
10. [Safety, rights and security model](#10-safety-rights-and-security-model)
11. [Data stores](#11-data-stores)
12. [Measured production performance](#12-measured-production-performance)
13. [What is not working](#13-what-is-not-working)
14. [What needs fixing, ranked](#14-what-needs-fixing-ranked)
15. [What is coming](#15-what-is-coming)
16. [History](#16-history)
17. [How to keep going](#17-how-to-keep-going)
18. [Traps that have already cost time](#18-traps-that-have-already-cost-time)

---

## 1. What this is

An approval-gated [LangGraph](https://langchain-ai.github.io/langgraph/) pipeline
that repurposes **authorized** short-form tennis footage between YouTube Shorts
and TikTok. It discovers candidate clips from named creator accounts, filters
them through metadata, media and local-vision gates, cuts a 20–45 second vertical
edit (with 30–45 seconds preferred), generates a hook and platform metadata with
local models, sends the exact
rendered file to a human on Telegram, and publishes only after that human taps
Approve.

The destinations are one YouTube channel (`YOUTUBE_EXPECTED_CHANNEL_ID`
`UCF7vuZqwbtxWTXyGsQK5Udw`, revalidated immediately before every upload) and the
TikTok account `alcarazattack`.

Three things define the design more than any feature:

- **A human gates every post.** Nothing publishes without a Telegram button
  press. The supervisor, the scheduler and the workers cannot approve anything.
- **It runs free.** Discovery, vision, text generation, rendering and watermark
  repair are all local. The paid Apify path exists but the live budget ceiling is
  `RUN_BUDGET_MAX_DAILY_SCRAPER_USD=0`, so no cycle can spend money.
- **It fails closed.** Rights, visibility, publication history and content
  quality are all gates that stop a run rather than degrade it. A repair that
  cannot be verified fails the render instead of shipping a damaged frame.

The system ranks observable signals. It cannot guarantee virality, and the
README says so on purpose.

---

## 2. Current state at a glance

| | |
|---|---|
| Live since | 2026-07-19 (first publication) |
| Host | one M1 MacBook Pro, 16 GB, macOS 25.6 |
| Deployment | 2 user LaunchAgents (1 supervisor + weekly digest) |
| Lifetime publications | **26** — 15 YouTube Shorts (success), 9 TikTok (success, July, all forced private), 2 TikTok (`drafted`) |
| Visible TikTok output | **zero**, lifetime |
| Tracked YouTube views (72 h windows, 14 videos) | 91,372 |
| Subscribers gained across those | 29 → **0.032 % conversion** |
| Mean retention | 71.5 % average-view-percentage |
| Render success rate, all time | 65 of 131 attempts (**50 %**) |
| Tests | 1,889 passed, 2 skipped across 124 files; `ruff check .` green |
| Config surface | 399 settings in `config.py` |
| Python LOC | 62,213 (repo, excl. tests) + 49,903 (tests) |

At the 2026-09-06 deployment validation, the named-profile
TikTok-to-YouTube supervisor owned the shared sidecars, the weekly digest was
installed, and the invalid search-mode supervisor was absent.

---

## 3. Architecture

```
Supported launchd topology (macOS user LaunchAgents)
  │
  ├── com.alcarazattack.pipeline.tiktok-to-youtube
  │     supervisor.py --interval 900 --jitter 60
  │       └── route tiktok_to_youtube, --discovery-mode profiles
  │             --accounts example_creator_a example_creator_c
  │             --backup-accounts example_creator_e
  │       └── owns the sidecars: feedback worker + operations dashboard
  │
  └── com.alcarazattack.digest.weekly
        digest_worker.py --send

supervisor.py  (per cycle)
  ├── scheduler.py           free local gates → may this cycle run at all?
  │     └── run_pipeline.py  → LangGraph, up to the approval interrupt
  ├── approval_worker.py     one per paused thread; drives Telegram, resumes
  └── sidecars (best effort, never block a post)
        feedback_worker.py · performance_worker.py · publish_queue_worker.py
        source_health_worker.py · source_prospect_worker.py
        competitor_worker.py · youtube_oauth_health_worker.py
        tiktok_handoff_worker.py
        operations.py serve (dashboard on 127.0.0.1:8787)
```

The **scheduler** is the money and machine gate. It decides using only free local
state whether a cycle may proceed, in this order (`scheduler.evaluate_cycle`):

1. `machine_saturated` — free disk below `RESOURCE_MIN_FREE_DISK_GB` (8.0), load
   per core above `RESOURCE_MAX_LOAD_PER_CORE`, or on battery when
   `SCHEDULER_PAUSE_ON_BATTERY` is on (it is currently off). First, deliberately:
   a saturated box then costs nothing.
2. `posting_window_closed` — outside the effective timezone's audience window.
   `SCHEDULER_POSTING_WINDOWS_BY_WEEKDAY` may provide a different start/end pair
   for each local weekday; any omitted day uses the global start/end fallback.
3. `cadence_met` — discovery already ran its `SCHEDULER_RUNS_PER_DAY` allowance,
   or already ran in the current UTC cadence slot.
4. `frequency_capped` — the destination already posted its daily maximum.
5. `candidate_queue_ready` — enough approved candidates are already queued.
6. `budget_exhausted` — the day's reservation would exceed a ceiling.

An operator `/search` through Telegram lifts (3) only. It does not lift the
budget, the window, or the post cap — "a chat message is not authorization to
cross any of them."

The **supervisor** starts `approval_worker.py` only when the pipeline actually
reached an approval interrupt. Cadence skips produce no Telegram message.

---

## 4. The graph, node by node

`graph.py` builds a `StateGraph` over `PipelineState` (`models.py`), checkpointed
to SQLite so a run can be paused at the human gate and resumed hours later by a
different process.

```
START → preflight ─┬→ END (failed)
                   └→ scout ─┬→ END (no candidate)
                             └→ strategy ─┬→ render ─┬→ END (render failed)
                                          │          └→ trend_intelligence
                                          └→ optimize      ↓
                                                      optimize
                                                           ↓
                                              publication_options ─┬→ END
                                                                   └→ approval
                                                                   (interrupt)
                        approval ─┬→ publish → END
                                  ├→ revision → {optimize | render | strategy}
                                  └→ END
```

### preflight — `preflight_node`, `services/preflight.py`
Validates the whole route before a scraper can launch anything. Checks the two
local Ollama models exist, OAuth health, rights grants for every named account,
approved-account membership, destination capability, and the last terminal
publish failure for the destination (so a TikTok 403 refusal stops the cycle
before it renders a post TikTok will refuse). An unusable **primary** account
fails the run; an unusable **backup** is dropped from the tier with a `WARNING:`
line, because a backup is optional by construction.

### scout — `scout_node` (Agent 1)
Fetches candidates, then applies gates in a fixed order
(`_qualify_scout_candidates`):

1. `filter_source_quality` — view floor, weighted engagement rate, duration,
   age ceiling, minimum-age hold, pre-edited format rejection.
2. **Reuse-rights filter** — account in `APPROVED_SOURCE_ACCOUNTS` *and* an
   active rights-ledger grant for this exact route and territory.
3. **Publication history** — every already-published or already-queued source key
   removed.
4. **Negative-verdict cache** — sources an unexpired local analysis already
   rejected.
5. Same-day Telegram rejections (when the YouTube daily goal is on).
6. Sort by `source_quality_sort_key`, then interleave by account so one channel
   cannot monopolise the analysis budget.
7. Bound to `SOURCE_ANALYSIS_CANDIDATE_LIMIT`, with a separate cap on long
   mineable sources.
8. **Media + vision analysis** — ffprobe/FFmpeg for resolution, fps, bitrate,
   black-frame ratio, motion, scene changes; local Ollama vision on sampled
   frames for court visibility, active point, obstructive text, decorative text,
   foreign watermark, vertical fit and viral-moment scores.

Escalation ladder when the primary tier comes back empty: backup accounts →
free YouTube search fallback → clean-source substitution / same-moment match /
official alternative. Two guards deliberately refuse to widen: if the pool was
emptied **only** by the rights gate, or held **only** by the minimum-age
schedule, the run stops instead of escalating. Both guards were rewritten on
2026-08-11 because they were computed from the survivors rather than from what
did the rejecting, and consequently fired on almost every cycle.

### strategy — `strategy_node` (Agent 2, `agents/strategist.py`)
Produces a `CreativeBrief`: which source, which clips with source-relative
timestamps and roles (`primary` / `replay`), a grounded 3–7 word hook, and fact
checks. The LLM chooses only the hook text — clip timing is deterministic, which
keeps the prompt small and malformed timelines impossible.
When the opt-in analysis experiment is active for YouTube, the same source key
receives a stable control/treatment assignment. Treatment adds one grounded
3–12 word visible-action observation; unsupported names, scores, outcomes,
contacts, and hype fall back to deterministic copy.

### render — `render_node` (Agent 3, `services/renderer.py`)
The largest and most failure-prone stage. 4,107 lines. It transcodes the source
if needed, runs the watermark detection and removal ladder (§6), then invokes
Remotion through `watermark/scripts/renderEdit.mjs` to produce a 1080×1920 H.264
file at 30 fps with `colorSpace: "bt709"` and `jpegQuality: 100`. Output is
validated as a decodable 1080×1920, 20–45 second video with audio before anything
downstream sees it. The 20–30 second tier is an opt-in starvation rescue for a
complete native source; ranking still prefers 30–45 seconds and never pads or
replays footage. Audio is loudness-normalised.
Before rendering, deterministic source dimensions, bitrate, technical quality,
local vision, and account-specific watermark work produce a 0–100 renderability
score shown to the reviewer. Terminal production attempts record elapsed time,
retry count, outcome, and the score in a private 30-day ledger.

### trend_intelligence — `agents/trend_intelligence.py`
Ranks public metadata already in the discovery pool and hands Agent 4 sanitized
title openings, caption patterns, hashtags and phrases. Advisory only; trend text
is treated as untrusted input and cannot widen what the optimizer is allowed to
name.

### optimize — `optimize_node` (Agent 4)
Generates platform metadata: title, caption, tags, hashtags, attribution,
playlist. Output is checked for **grounding** — every named player, event and
outcome must be supported by the source facts. Ungrounded output is repaired or
replaced by a deterministic fallback. The YouTube title rule ("4–5 words, name a
player, one trailing emoji, never ask a question") is measured off 40 videos from
the two reference accounts, not chosen.

### publication_options
Queries live destination permissions — TikTok `creator_info`, YouTube channel
identity — and refuses to continue if the destination cannot honour the
configured privacy or interaction settings.

### approval — `human_approval_node`
`interrupt()`s the graph. `approval_worker.py` then sends **two** Telegram
messages: the rendered video carrying the Approve / Reject / Add feedback
keyboard, and a reply to it holding the untruncated post details. The resume is
bound to SHA-256 digests of both the video bytes and those exact post details, so
nothing can change between the human's eyes and the upload.
While another revision remains, the first card also offers direct metadata
revision and, when available, alternate-source actions. The buttons route through
the existing fixed feedback categories; they do not bypass approval.

### revision — `revision_node`, `services/brief_revision.py`
A rejection with a named reason routes to the narrowest node that can repair it:

| Reason | Route | Cost |
|---|---|---|
| Bad title/caption | `optimize` | seconds, no GPU |
| Weak hook | `optimize` (only while `RENDER_BURN_HOOK_TEXT=false`) | seconds |
| Too long | `render` — trims by arithmetic | one render |
| Watermark visible | `render` — re-runs the removal path | one render |
| Wrong moment | `strategy` — different cut, same footage | one render |
| Wrong clip | `strategy` — retires that source, next candidate | one render |
| Other | ends the run | — |

Two rounds per video; the third rejection is terminal. Each rebuilding round is
charged against `RUN_BUDGET_MAX_DAILY_RENDERS` before it starts. A revision that
comes back byte-identical is detected by fingerprint and ends the run saying the
note could not be applied.

### publish — `publish_node` (Agent 5, `services/publisher.py`)
Resumable chunked upload to YouTube (with opt-in playlist filing and processing polling)
or TikTok Direct Post / Inbox draft. Every attempt is written to a transactional
`publish_attempts` ledger with `UNIQUE (source_platform, source_key,
destination_platform)` and `UNIQUE (destination_platform, content_sha256)`, so
the same source or the same bytes can never reach one destination twice, across
process restarts and checkpoint resumes. A killed publish leaves a
`needs_reconciliation` row that only `retry_publish.py --confirm-not-published`
can clear.

The approval digest also binds a per-run YouTube altered/synthetic-media
decision. A render that synthesized replacement pixels is disclosed even when
the global default is false. Playlist filing is disabled by default; enabling it
adds `youtube.force-ssl` to the next authorization instead of requesting the
broad `youtube` scope.

### Auto-approval, the one exception
`_auto_approval_grant` allows exactly one case to publish unreviewed: a source
mark was detected and the **edit moved away from it** (`shifted`, `trimmed`,
`cropped`). Every frame that ships was photographed without the mark on it, so
there is no synthesised pixel to inspect. A `repaired` outcome, or no detected
mark at all, always asks a human — keying on "no reconstruction happened" alone
would auto-approve the entire pipeline.

---

## 5. Feature inventory

### Discovery
- Free local `yt-dlp` profile discovery for both YouTube and TikTok, cache-first,
  bounded concurrency, shell-free subprocesses.
- Charge-capped Apify Actor path for TikTok profiles/search (disabled by budget).
- Free, credential-free YouTube search fallback with per-query and total caps.
- Deterministic marquee-tournament hints from a local seasonal calendar
  (`services/tennis_calendar.py`) — the single source of truth after three
  independently drifted tournament lists were merged on 2026-08-11.
- Primary / backup account tiers, tried in the same cycle, never blended.
- Source age scheduling: `SOURCE_MIN_AGE_DAYS` hold plus `MAX_SOURCE_AGE_DAYS`
  ceiling, with `PRIMARY_SOURCE_IGNORES_MAX_AGE` exempting the primary tier.
- Long-source **segment mining**: a source up to 12 minutes is scanned in
  overlapping windows using FFmpeg motion and 1-second audio energy; two
  non-overlapping windows share one 8-frame vision request.
- **Preview mode**: bounded 360p private previews decide the window before any
  full-quality download.
- Source registry with health probing, quarantine and bounded retry backoff.
- Free metadata-only prospect discovery, strictly separated from authorization.

### Quality gating
- Metadata gates: views, weighted engagement rate, duration, age, pre-edited
  format detection.
- Media gates: resolution floors, fps floor, bitrate floor, black-frame ratio,
  mean motion, scene-change count, maximum upscale factor.
- Local Ollama vision (`qwen2.5vl:3b`) returning a strict `SourceVisualAssessment`
  of 17 typed fields, plus four second-pass confirmations (watermark, framing,
  point payoff, creator text).
- Aspect-ratio policy: 3:4 and 4:5 only via contain/letterbox, never zoom-crop.
- Negative-verdict cache so a rejected source is not re-downloaded next cycle.
- `services/quality_calibration.py` — benchmark cases and threshold
  recommendations for tuning the gates against recorded evidence.

### Editing and rendering
- Self-hosted Remotion 4.0.486 project in `watermark/`, React 19 + Tailwind 4.
- 1080×1920, 30 fps, uniform contain scaling, clean letterboxing, no zoom.
- Optional generated titles (1.25 s) and clip labels (capped at 1.5 s).
- Opt-in grounded analysis callout (2.2 s), placed near mid-edit without
  overlapping opening or channel-brand windows.
- Channel sign-off: `AlcarazAttack_watermark_ALPHA.mov`, ProRes 4444 + alpha,
  1215×2160, 60 fps, 286 frames, built in DaVinci Resolve/Fusion — composited by
  `AlcarazEdit`, placed at a quiet moment in the frame.
- Subscribe cue (`subscribeCue.ts`), MADE BY sweep (`madeBySweep.ts`), channel
  mark cover (`channelMarkCover.ts`) — each with its own unit tests.
- Persistent bundle cache, serialized bundle writes, render lock, retry before
  discard.
- Audio loudness normalisation to a target LUFS with true-peak and range limits.
- Optional ML source upscale rescue (`upscale_source.py`) — currently **off**;
  measured at ~12 minutes per source.

### Metadata and learning
- Grounded hook and metadata generation via local Ollama `qwen2.5:7b`; text
  requests use a 300-second transport deadline so a stalled response cannot
  occupy the 30-minute scheduler budget indefinitely.
- Ungrounded model output receives one constrained regeneration before the
  source-derived fallback. Final title, caption, tag and hashtag limits are
  validated deterministically, and audit rows retain the bounded fallback
  reason, attempt count and platform-rule failures.
- Trend intelligence agent, advisory, bounded, sanitized.
- Owned-post performance collection at 24 h and 72 h from the YouTube Analytics
  **day series** (historical, so a window never closes unmeasured).
- Pre-registered highlight/analysis experiment joined to settled 72 h metrics;
  conversion winner withheld until both cohorts meet the sample floor and the
  retention guardrail.
- Competitor intelligence: 17 channels configured, 12 with captured data;
  patterns ranked by **within-channel outperformance** so channel size cancels.
- Weekly digest (`digest_worker.py`) producing an offline HTML report plus a
  Telegram summary — it proposes and never applies.
- Reviewer feedback: sanitized, classified into 17 fixed categories, stored in
  private SQLite; only aggregate rules reach prompts, never raw prose.

### Review and control
- Reply-grouped Telegram review with digest-bound resume, editable status cards,
  and one-hour grouping for identical operational alerts.
- Reject-with-reason revision loop, 2 rounds, cost-ranked repairs.
- Telegram commands: `/status`, `/actions`, `/search`, `/report`, `/help` run
  immediately; `/approve`, `/reject`, `/retry` require a confirmation button.
  The action center gives pending TikTok Inbox handoffs explicit Published and
  Failed reconciliation controls.
- Approved-candidate queue: prepare early, publish inside the audience window,
  with atomic leasing and digest revalidation.
- Operations dashboard on loopback only, allowlisted counters, no state changes.
- Action center for pending reviews, queue depth, TikTok Inbox/SLA, and OAuth;
  bounded Telegram reminders for unfinished TikTok Inbox handoffs.
- Uptime heartbeat to healthchecks.io per LaunchAgent, with `/start`, success
  and `/fail` signals plus local route-readiness and failure-streak state.
- Encrypted AES-256-GCM private-state backups (`backup_private_state.py`) with a
  private verification receipt used for freshness reporting.

---

## 6. The watermark subsystem

This is the single largest engineering investment in the project and the single
largest source of render failures. It exists because source creators stamp their
own handle on footage the pipeline is licensed to re-edit.

### Detection
Template-matched, not heuristic. The operator captures one
`<handle>.wmtemplate.pgm` per account from a clip where the mark is fully drawn:

```bash
python manage_watermark_templates.py capture --account <handle> \
  --video <clip.mp4> --timestamp <seconds> --box X:Y:W:H --dry-run
```

The box is in **normalised 1080×1920 contain-fit coordinates**, not the video's
own pixels. An account with no installed template is never scanned and never
edited. Detection asks "is this THAT creator's wordmark?", so a stale template
means silent no-ops rather than false positives.

Always-on low-contrast marks use a separate `.wmpersist.pgm` template captured
with `manage_watermark_templates.py capture --persistent`. That pass matches the
creator shape against a temporal-minimum image and requires it across a majority
of samples; it does not weaken the animated detector's IoU policy.

Dim or polarity-inverting marks use the independent `.wmcontrast.pgm` template
path captured with `--local-contrast`. It thresholds absolute detail against a
local low-pass image, so it does not lower the normal detector's global luma
floor. Marks whose shape changes during a wipe, cursor pass, or other animation
use repeated `--phase-timestamp` arguments; capture stores `phase-00`,
`phase-01`, ... variants, and the detector matches each variant independently
before merging their time-varying footprints.

Successful scans, including clean results, are cached by source SHA-256, account,
requested and fallback windows, detector version, every scalar detector parameter,
the detector implementation bytes, and the exact installed template bytes. The
cache is checked before and after the shared render lock. A timeout is never cached.
Changing detector code, thresholds, or a template therefore forces a cold scan
without an operator clearing the cache.

The local clean-plate repair decodes only the marked window plus its donor
margins, detects hard shot boundaries inside that bounded span, excludes every
donor outside the target shot, and reconstructs independent target frames across
four bounded workers. A repair interval that itself crosses a cut is refused.
Before 2026-09-06 it calculated the decode bounds but still decoded the full
source to PNG; a measured 5.75-second repair dumped 2.2 GB before reconstruction.
The corrected production replay repaired all 301 target frames in about 210
seconds with 14 donors, minimum donor depth 10, and 0.0% guessed pixels.

Source-retirement entries carry a separate repair-policy fingerprint. It covers
the renderer, inpainting adapters and verification scripts, all installed
watermark templates, the selected backend and every clean-plate acceptance/runtime
setting. A repair implementation, template, or policy change automatically
reopens previously unrepairable sources instead of preserving a stale rejection.

Marks on these accounts are typically **transient** — around 3 seconds, once per
clip, often past the 17-second mark — and semi-transparent, so the pixel beneath
one is never frozen. Freeze-based and median-difference detectors miss them
entirely while firing on slow motion. Persistent-edge lift works, because edges
survive alpha blending.

A detector bug found on 2026-08-23 explains a long run of "the template finds
nothing": `_watermark_residue_blobs` gave each row a single interval spanning its
leftmost and rightmost lit pixel, so anything sharing a scanline fused into one
blob. `_watermark_row_runs` now splits each row into runs with a 64-pixel merge
gap — a two-sided constraint that must exceed the widest gap *inside* one mark
and stay under the distance to unrelated residue (341 px measured).

### Removal ladder, cheapest and safest first
1. **`_clean_window_shift`** — move the edit window to a stretch the mark was
   never on. Free and perfect. Fails when the clean run is shorter than the clip
   needs.
2. **`_clean_window_trim`** — shorten onto clean footage.
3. **Repair** — reconstruct only the marked region, with the channel sign-off
   covering damage the repair gate explicitly tolerated.
4. **`frame_crop_clearing`** — if repair fails, crop the mark out of frame when
   allowed by `SOURCE_MARK_MAX_CROP_SHARE`.
5. **Fail the render.** A mark that cannot be dealt with is never blurred over or
   cut around, because a Short with footage missing must never reach a
   destination.

Steps 3 and 4 require an active exact-route grant that explicitly permits
watermark removal. Every result still passes the Telegram human gate.

### Private deployment canary
Production keeps a versioned, owner-only fixture inventory under
`SOURCE_WATERMARK_CANARY_DIR`. At least one 30-45 second `full` fixture is
required. Every templated cleanup account also requires a marked `full` or
`detection` control and a `negative` control from manually verified clean
footage. Add further detection controls for other template variants:

```bash
.venv/bin/python watermark_canary.py install \
  --source /private/path/to/marked-source.mp4 --account <handle> \
  --source-platform tiktok --destination-platform youtube_shorts \
  --clip-start 5 --clip-end 35 \
  --expected-start 26.75 --expected-end 31.75 \
  --expected-box 394,1391,289,94
.venv/bin/python watermark_canary.py run --force
.venv/bin/python watermark_canary.py inventory
```

The run bypasses the scan cache for every fixture. Marked controls require
temporal and spatial overlap with the expected mark; negative controls require
zero matches. The full control additionally loads through the normal renderer,
requires the `repaired` ladder outcome, validates the final 1080x1920 video and
audio, and rescans that final MP4 to prove the source template no longer matches.
Only a small result JSON remains; rendered media is removed. With
`SOURCE_WATERMARK_CANARY_ENABLED=true`, LaunchAgent install and restart run this
gate before writing or unloading anything. A failure leaves the current service
running. `operations.py status` reports the latest allowlisted result and alerts
with `watermark_canary_not_ready` when an enabled gate is missing, failed, or
stale against the current repair-policy fingerprint. Render-failure alerts use
the latest matching pass as their active epoch while retaining older outcomes as
historical context.

### Repair backends
| Backend | What it is | Status |
|---|---|---|
| `clean_plate_local` | `tools/clean_plate.py` — learns a clean background plate from neighbouring frames, homography-recovers the region | **live** |
| `vsr_local` | VideoSubtitleRemover STTN/TBE or LaMa modes | available |
| `propainter_local` | ProPainter, CUDA, local | available, needs weights |
| `propainter_remote` | signed, replay-protected GPU worker over an SSH tunnel | built, `gpu_worker.py` + `services/gpu_tunnel.py` |

**There is no neural inpainting model installed.** No `.pth`/`.ckpt`/`.onnx`
weights exist anywhere in the tree, and `onnxruntime` is not in `.venv-vsr`. The
mode names mislead: `sttn` is Temporal Background Exposure (copy background from
other frames) and `lama` falls back four tiers to per-frame `cv2.inpaint`. TBE
painted black blobs over a changing scoreboard, which is why `VSR_MODE` was
switched to `lama` on 2026-08-18. Adding real LaMa weights is a licence decision,
not just a download.

`CleanPlateLocalAdapter` derives **every** knob from the detected region — the
box, the window, and frame counts held in seconds and resolved against the probed
fps. Two counter-intuitive traps, both found by measurement:

- Do not widen `--start/--end` by the hold as well as passing `--hold-frames`.
  Donors come from outside the working window, so widening pushes the donor pool
  away from every target: guessed share went 0.00 % → 16.2 %.
- Derive the component cap from one timeline span, not the union footprint. The
  union covers a travelling bar's whole path (10,321 px against a widest span of
  7,967), high enough for a player's kit to fit under.

`SOURCE_WATERMARK_QUALITY_PROFILE=strict` centralizes the production quality
decision. It permits only `clean_plate_local`, requires zero guessed pixels,
same-shot donor provenance, zero moving-subject contact, no material per-frame
residual, at least ten donor observations for every repaired pixel, and passing
containment, coverage, timing, boundary-seam, and temporal-flicker checks. It
also requires human approval and disables cleanup covers, crops, and the extra
refinement shortcut. Clean-plate and verifier reports are reduced to a
secret-free QA record whose evidence digest and measurements are shown in
Telegram and bound into the approval digest. Bounded before/repaired/amplified-
difference contact sheets are hash-bound, sent as replies beside the review,
and removed locally after the decision. `balanced` preserves the individual
operator thresholds for staged comparison and canary work.

Watermark cleanup also has an account-and-policy circuit breaker. By default,
three consecutive mechanical failures or two consecutive reviewer reports that
a repaired video still contains the source mark quarantine cleanup for that
account for seven days. The quarantine cannot change rights records and applies
only to the exact repair-policy fingerprint; operations status exposes counts
and alerts.

Remotion receives a duration-aware H.264 bitrate, maximum rate, and buffer size
on the first delivery encode, capped by `REMOTION_VIDEO_BITRATE_CAP_BPS`. The
oversize post-render transcode remains a fail-safe, not the normal path, which
avoids another lossy generation over repaired pixels.

`SOURCE_WATERMARK_SELECTED_WINDOW_FIRST=true` scans the source interval that
can actually reach the edit before unused footage. A clean selected interval
returns immediately. A detected mark escalates to the affordable wider source
window so a later shift or trim never treats unscanned footage as clean.

`CLEAN_PLATE_MAX_SUBJECT_PIXELS` is deliberately 0. It cannot be inferred: a
sound repair peaked at 1,665 px across 20 frames while the erasure the gate
exists to catch peaked at 1,560 px across 5. Same magnitude, opposite meaning.

Measured cost on the M1: repair ~301 frames in ~9 min, verify ~3 min, **~12 min
total**, against an 1800 s scheduler SIGKILL for the whole cycle.

### Which accounts actually carry a mark
Audited across 17+ clips with a detector validated against both a known mark and
synthetic injected marks:

| Account | Mark | Note |
|---|---|---|
| `@example_creator_d` | MADE BY EXAMPLE_CREATOR_D | ~3 s at t≈19–21 s, 2 of 4 clips |
| `@example_creator_r` | EXAMPLE_CREATOR_Q | 4 of 4 |
| `@example_creator_f` | example_creator_f | 4 of 4 |
| `@example_creator_g` | EXAMPLE_CREATOR_G | 4 of 4 |
| `@example_creator_n` | example_creator_r | persistent — the only always-on mark found |
| `@example_creator_a` | none | broadcast furniture only |
| `@example_creator_b` | none | narrative captions, not a mark |
| `@example_creator_h` | none | centred caption text |
| `@example_creator_m` | EXAMPLE_CREATOR_M, real but undetectable | luma 73–104 against a `>170` filter |

Do not capture templates for accounts whose persistent screen content is
broadcaster graphics or the edit's own captions. A template there teaches the
pipeline to erase content it must not touch. Captioned narrative edits should be
**rejected as candidates**, not repaired — advancing past one graphic just lands
on the next.

---

## 7. Technology stack

### Runtime (`requirements.txt`, Python 3.11)
`langgraph 1.2.8` · `langgraph-checkpoint-sqlite 3.1.0` · `langchain-openai 1.3.3`
· `langchain-ollama 1.1.0` · `pydantic 2.13.4` · `pydantic-settings 2.14.2` ·
`openai 2.44.0` · `httpx 0.28.1` · `aiosqlite 0.22.1` · `anyio 4.14.1` ·
`tenacity 9.1.4` · `python-dotenv 1.2.2` · `cryptography 49.0.0` ·
`ffmpeg-python 0.2.0` · `yt-dlp 2026.8.19` · `yt-dlp-ejs 0.8.0`

Dev deps are only `pytest 9.1.1` and `pytest-asyncio 1.4.0`, deliberately split
so the token-holding runtime venv carries no test tooling.

### Notably absent
**No `numpy`, no `opencv-python`, no `Pillow`** in `requirements.txt` or `.venv`.
This is architectural, not an omission: every video operation shells out to
FFmpeg or is handed to the VSR / GPU inpainting service. Do not write cv2/numpy
code intended to run inside this pipeline — it cannot import. For ad-hoc analysis
outside it, `$HOME/.pyenv/shims/python3` (3.10) has cv2 4.10 + numpy 2.2.

### Rendering (`watermark/package.json`, Node)
Remotion 4.0.486 (`@remotion/bundler`, `cli`, `renderer`, `google-fonts`,
`tailwind-v4`) · React 19.2.3 · Tailwind 4.0.0 · TypeScript 5.9.3 · ESLint 9.

### Local models (Ollama)
- `qwen2.5:7b` — strategist and optimizer text
- `qwen2.5vl:3b` — source vision

Both are **hard preflight requirements**, about 8 GB together. If either is
missing the cycle dies ~0.3 s in.

### FFmpeg — and this is not one decision
- `npx remotion ffmpeg` handles ordinary frame extraction, cropping and probing.
- It **cannot** run the watermark prefilter: that build is configured
  `--disable-filters`, so it has no `fps` or `geq` filter and no rawvideo muxer.
- `/opt/homebrew/bin/ffmpeg` (8.1.1) does run that chain, via `FFMPEG_BIN`.

### External services
Telegram Bot API (review + alerts) · YouTube Data + Analytics API (OAuth) ·
TikTok Content Posting API (OAuth + PKCE) · healthchecks.io (uptime) ·
Apify (optional, budget-disabled) · tesseract (OCR, via Homebrew).

---

## 8. Codebase map

### Root entry points
| File | Lines | Purpose |
|---|---|---|
| `graph.py` | 3,468 | LangGraph definition, all five agent nodes, routing |
| `config.py` | 3,504 | `Settings` — 376 fields, validators, fail-closed rules |
| `models.py` | 1,548 | Pydantic state, briefs, assets, results, enums |
| `scheduler.py` | 1,571 | budget/window/cadence gate, subprocess lifecycle |
| `supervisor.py` | 1,206 | unattended cycle loop, sidecar management |
| `approval_worker.py` | 1,301 | Telegram review rounds, resume, revision loop |
| `run_pipeline.py` | 985 | CLI, budget reservation, funnel recording, exit codes |
| `operations.py` | 272 | `status`, `serve`, `canary queue` |
| `diagnose.py` | 272 | one-pass read-only health report |
| `simulate_pipeline.py` | 119 | zero-side-effect end-to-end simulation |

Management CLIs: `manage_launch_agent.py`, `manage_remotion_runtime.py`,
`manage_creative_experiment.py`, `prepare_original_analysis.py`,
`manage_rights.py`, `manage_sources.py`,
`manage_watermark_templates.py`, `authorize_youtube.py`, `authorize_tiktok.py`,
`backup_private_state.py`, `retry_publish.py`, `deploy_gpu_worker.py`,
`initialize_canary_environment.py`, `diagnose_watermark.py`, `watermark_canary.py`.

Sidecar workers: `feedback_worker.py`, `performance_worker.py`,
`publish_queue_worker.py`, `source_health_worker.py`, `source_prospect_worker.py`,
`competitor_worker.py`, `youtube_oauth_health_worker.py`, `digest_worker.py`,
`gpu_worker.py`.

### `services/` — 64 modules plus a Swift OCR helper
Grouped by concern:

- **Discovery** — `scraper.py` (2,149), `downloader.py`, `scrape_cache.py`,
  `source_quality.py`, `source_registry.py`, `source_prospect_discovery.py`,
  `source_matcher.py`, `highlight_miner.py`, `tennis_calendar.py`
- **Analysis** — `media_analysis.py` (3,354), `media_analysis_cache.py`,
  `media_integrity.py`, `source_quality.py`, `macos_vision_ocr.swift`
- **Render + watermark** — `renderer.py` (4,463), `video_inpainting.py` (2,463),
  `gpu_inpainting.py`, `gpu_tunnel.py`, `propainter_segment.py`,
  `watermark_avoidance.py`, `watermark_canary.py`, `watermark_policy.py`,
  `source_upscaler.py`
- **Publishing** — `publisher.py` (1,442), `publish_ledger.py`,
  `candidate_queue.py`, `youtube_oauth.py`, `youtube_oauth_health.py`,
  `tiktok_oauth.py`, `oauth_tokens.py`, `youtube_playlists.py`
- **Review** — `telegram.py`, `telegram_commands.py`, `telegram_command_runner.py`,
  `telegram_format.py`, `telegram_review_registry.py`, `reviewer_feedback.py`,
  `brief_revision.py`
- **Learning** — `youtube_performance.py`, `competitor_intelligence.py`,
  `trend_intelligence.py`, `niche_trend_guidance.py`, `weekly_digest.py`,
  `digest_analysis.py`, `digest_html.py`, `digest_report.py`, `weekly_report.py`
- **Governance** — `rights_ledger.py`, `run_budget.py`, `preflight.py`,
  `resource_preflight.py`, `audit.py`, `discovery_funnel.py`,
  `discovery_diagnostics.py`, `operations_status.py`
- **Security** — `subprocess_security.py`, `url_security.py`,
  `checkpoint_security.py`
- **Infrastructure** — `llm.py`, `uptime_ping.py`, `uptime_heartbeat.py`,
  `cache_maintenance.py`, `quality_benchmark.py`, `quality_calibration.py`

### `watermark/` — the Remotion project
`src/AlcarazEdit.tsx` is the delivery composition. `AlcarazMadeBy.tsx` is no
longer on the delivery path — the sign-off is a rendered Fusion asset now. Also
`channelMarkAsset.ts`, `channelMarkCover.ts`, `editTiming.ts`, `madeBySweep.ts`,
`subscribeCue.ts`, `brandPalette.ts`, each with a `.test.ts` beside it.
`scripts/renderEdit.mjs` is the render entry; `scripts/measureMark.mjs` measures
the mark's lockup instead of trusting constants.

### `tests/` — 121 files, 1,840 passing tests and 2 skips
Two opt-in integration suites that render real frames:
`RUN_RENDER_INTEGRATION=1` (900 frames) and `RUN_PROPAINTER_INTEGRATION=1`
(5-second synthetic fixture, no network).

### `docs/`
`next-steps.md` (short current operational queue) · `growth-optimization-plan.md` ·
`archive/2026-08-24-session-handoff.md` · `private-backups.md` · `privacy-policy.md` ·
`terms-of-service.md` · `docs/tiktok-audit/app-review-payload.md` ·
`{plans,specs}/` — TDD plans and designs written before the work.

---

## 9. Operational surface

### Daily health check
```bash
.venv/bin/python manage_launch_agent.py status
.venv/bin/python diagnose.py
.venv/bin/python operations.py status
.venv/bin/python watermark_canary.py status
```

Before installing, run the non-mutating deployment contract with the exact label,
route, discovery mode, primary accounts, and backups:

```bash
.venv/bin/python manage_launch_agent.py \
  --label com.alcarazattack.pipeline.tiktok-to-youtube \
  verify --route tiktok_to_youtube --discovery-mode profiles \
  --accounts example_creator_a example_creator_c --backup-accounts example_creator_e
```

This refuses unknown settings-shaped `.env` keys, runs route preflight, the
watermark inventory and isolated queue canary, and prints a non-secret effective
configuration manifest. It also verifies that installed Remotion packages match
the exact npm lock. It does not stop or restart either supervisor. Use
`manage_remotion_runtime.py sync` before verification when that check reports
dependency drift; the command refuses to run while the render lock is held.

`operations.py status` distinguishes a loaded process from a route-ready cycle.
It reports the latest cycle, last gate-passing cycle, last productive cycle,
consecutive hard failures, last confirmed YouTube publish, Telegram transport
health, stale reviews, queue replenishment blockers, metadata fallback reasons,
render phase p95 timings, and private-backup freshness. Metadata outcomes are
release-fingerprinted: older optimizer events remain in the audit trail but do
not hold the current release in alert. Use `reconcile_reviews.py` without flags to preview
stale Telegram cards; only `--apply --clear-keyboards` changes the durable review
projection and removes obsolete buttons.

### Exit codes
| Code | Meaning |
|---|---|
| 0 | cycle completed |
| 20 | `EXIT_PIPELINE_NO_SUITABLE_VIDEO` — barren discovery |
| 21 | `EXIT_PIPELINE_ERROR` — **generic**, covers preflight, scout crash, render failure and OAuth alike |
| 75 | `EXIT_BUDGET_EXHAUSTED` |
| 124 | `EXIT_TIMEOUT` |

Exit 21 is not itself a diagnosis. Failed runs now write a sanitized structured
handoff with route, thread, stage, category, summary, and exit code to
`runs/last_discovery_reasons.json`. The scheduler accepts that handoff only when
its thread and exit code match the child it launched, then sends a typed
preflight, discovery, render, or watermark-removal alert. `diagnose.py` reports
the same record.

### Verification before claiming anything is fixed
```bash
ruff check .
.venv/bin/python -m pytest -q
npm run --prefix watermark lint
npm test --prefix watermark
.venv/bin/python simulate_pipeline.py --local-llm
.venv/bin/python run_pipeline.py --accounts example_creator_b example_creator_d \
  --route youtube_to_tiktok --preflight-only
```

CI runs `ruff check .`, and `from __future__ import annotations` hides missing
imports from everything except the linter. Both have to be green.

### Reading the funnel
```bash
sqlite3 -column runs/.alcaraz-attack-pipeline-ledgers/discovery_funnel.sqlite \
  "select reason_code, count(distinct run_id) runs, sum(candidate_count) candidates
   from discovery_run_reasons where observed_at >= datetime('now','-7 day')
   group by 1 order by candidates desc;"
```

Reasons are written only on a **barren** run (`exit 20`), so this fills slowly.

---

## 10. Safety, rights and security model

- **`SOURCE_RIGHTS_CONFIRMED` + `APPROVED_SOURCE_ACCOUNTS` + an active
  rights-ledger grant** are all required, per account, per route, per territory.
  The grant must explicitly cover derivative editing, commercial use, audio and
  graphics; `manage_rights.py` refuses incomplete records. Cropping, covering,
  or repairing a creator watermark additionally requires the grant's explicit
  `watermark_removal_allowed` permission, which defaults to false for old grants.
- **Discovery and authorization are separate by design.** Prospect discovery
  never edits `.env`, never creates a grant, never enables a disabled source.
- **Visibility is gated three ways**: `ALLOW_PUBLIC_POSTS`,
  `PUBLISHER_REQUIRE_PRIVATE_FIRST_POST`, and the provider's own returned
  privacy options. TikTok additionally needs an audited client.
- **`ENVIRONMENT=production` fails closed** unless every service mock is off.
- **`Settings(extra="ignore")`** silently drops a mistyped field and falls back to
  the **production** default path. Two test fixtures did exactly that and read
  live data. Check field names against `config.py`.
- **Subprocesses are shell-free**, run with a minimal environment, resolve
  executables explicitly, and are killed as a process tree.
- **URLs are DNS-validated** against private ranges before any download or upload.
- **Private state** lives in marked, app-owned `0600` directories under `runs/`,
  outside Git, with an authenticated AES-256-GCM backup path.
- **Audit events are redacted, size-bounded, rotated, 30-day retained**, one
  `latest_state.json` per thread.
- **Feedback prose never reaches a prompt, command, URL or publish payload** —
  only fixed categories and bounded aggregate rules do.
- **Telegram commands that change anything require a confirmation button**;
  feedback text alone can never approve or publish.

Worth an operator's attention: all 11 rights grants in the live ledger name the
same licensor ("International Tennis Broadcast Federation") and the same evidence
reference (`REV-2026-9948X`). The ledger enforces shape, expiry and route
coverage — it cannot verify that the underlying document exists or covers what it
claims.

---

## 11. Data stores

All SQLite, all under `runs/.alcaraz-attack-pipeline-*/`, all gitignored.

| Store | Holds |
|---|---|
| `publish_ledger.sqlite` | every publish attempt, with the two uniqueness constraints |
| `rights_ledger.sqlite` | time-bounded grants with revocation |
| `candidate_queue.sqlite` | approved candidates awaiting the audience window |
| `discovery_funnel.sqlite` | per-run discovery outcomes and reason codes |
| `source_registry.sqlite` | source health, prospects, retry backoff |
| `youtube_performance.sqlite` | immutable 24 h / 72 h snapshots |
| `creative_experiments.sqlite` | immutable format assignment and settled 72 h outcome |
| `render_telemetry.sqlite` | 30-day render SLO and source-risk outcomes |
| `competitor_intelligence.sqlite` | competitor titles, tags, views, geometry |
| `run_budget.sqlite` | daily reservations and settlements |
| `youtube_oauth_health.sqlite` | secret-free OAuth verdict cache |
| `.alcaraz-attack-pipeline-feedback/` | sanitized reviewer feedback + categories |
| `.alcaraz-attack-pipeline-telegram-reviews/` | review registry, shared update cursor |
| `.alcaraz-attack-pipeline-audit/<thread>/` | `events.jsonl` + `latest_state.json` |
| `supervisor_heartbeat.json` | last cycle, route-ready/productive timestamps and failure streak |

**Two traps in the audit store.** The top-level `runs/audit.sqlite` is empty — a
decoy. And the test suite writes to the same per-thread store under
`thread_id = "local"`, where it dominates the counts: `revision_planned` once
read 210 events, all 210 of them tests, production zero. Always filter
`thread_id != "local"`.

---

## 12. Measured production performance

Read from the live ledgers on 2026-09-05.

### Publication
| Destination | Status | Count | Window |
|---|---|---|---|
| YouTube Shorts | success | **15** | 2026-07-25 → 2026-09-05 |
| TikTok | success | 9 | 2026-07-19 → 2026-07-24, all forced private |
| TikTok | drafted | 2 | 2026-08-16, 2026-08-22 |

Monthly: July 9 TikTok + 1 YouTube; August 13 YouTube + 2 drafts; September 1
YouTube so far.

### Channel performance (72-hour windows, 14 videos)
- 91,372 views · 29 subscribers · **0.032 % conversion** · 71.5 % mean retention

| Source account | Videos | Mean views | Best |
|---|---|---|---|
| `example_creator_c` | 4 | 15,716 | 23,306 |
| `example_creator_a` | 9 | 3,148 | 9,528 |
| `example_creator_e` | 1 | 173 | 173 |

Top five titles: *Federer slices return, Sinner counters* (23,306, 81 % ret.) ·
*Kyrgios slices past Alcaraz!* (19,845, 90 %) · *Alcaraz breaks serve, 6-5, 3-0*
(12,190, 81 %) · *Kyrgios smashes return, deuce!* (9,528, 80 %) ·
*Djokovic Slices Past Nadal!* (7,522, 75 %).

Two named players still beats one: the top four all name two.

Retention rose sharply in the second half of August — 64.6 % mean before
2026-08-19 against 83.9 % after (n=9 and n=5). The subscribe cue landed
2026-08-17 and conversion over the same split is 0.0282 % → 0.0348 %. Both splits
are too small to attribute; record them and re-measure.

### Cycle funnel (279 audit threads, production only)
Test rows (`thread_id = "local"`) are excluded — see §11.

| Event | Count |
|---|---|
| `pipeline_started` | 277 |
| `preflight_completed` | 202 |
| `preflight_failed` | 73 |
| `scout_completed` | 151 |
| `scout_failed` | 40 |
| `scout_backup_accounts_escalated` | 56 |
| `strategy_completed` | 136 |
| render events | 131 (**66 carried an error**) |
| `approval_interrupted` | 49 |
| `approval_completed` | 45 |
| `approval_worker_decision` | 41 |
| `revision_planned` | 22 |
| `revision_produced_no_change` | 5 |
| `approved_candidate_queued` | 15 |
| `publish_completed` | 13 |
| `approval_worker_timeout` | 13 (none since 2026-08-22) |
| `run_budget_exhausted` | 2 |

### Render failures — the single largest loss
| Error | Count |
|---|---|
| `TimeoutError: source watermark timing analysis timed out` | 41 |
| `Rendered media validation failed: ValueError` | 7 (all 2026-09-02) |
| `Rendered media validation failed: TimeoutError` | 6 |
| `TimeoutError: Remotion render timed out` | 5 |
| `RuntimeError: VSR could not repair …` | 2 |
| `SourceMarkUnrepairable: clean-plate could not repair …` | 2 |
| `ENOSPC: no space left on device` | 1 |
| `ValueError: source URL hostname could not be resolved` | 1 |
| Remotion `delayRender()` font fetch | 1 |

Every one of these discards a candidate that had already passed preflight,
discovery, quality, rights, vision and the strategist — the whole expensive part
of a cycle. Median failure burns ~17 minutes of the only machine in the system;
the worst burned 302.

### Discovery funnel reasons (14 days)
| Reason | Runs | Candidates |
|---|---|---|
| `view_floor` | 4 | 181 |
| `technical_quality` | 3 | 120 |
| `provider_unavailable` | 24 | 24 |
| `already_used` | 4 | 19 |
| `watermark_repair_unavailable` | 3 | 14 |
| `local_analysis_failed` | 3 | 14 |
| `high_edit_incoherent` | 1 | 1 |

`MIN_SOURCE_VIEW_COUNT=15000` remains the binding metadata gate.

### Source health
Healthy: `example_creator_a` (50 candidates, 4.6 M peak views), `example_creator_c` (35, 4.0 M),
`example_creator_f` (50, 1.3 M), `example_creator_g` (50, 1.0 M), `example_creator_h` (49, 858 k),
`example_creator_e` (22, 548 k).
Quarantined: `example_creator_b` (38 failures, `profile_empty`), `example_creator_d` (37,
`profile_empty`), `example_creator_l` (81 failures, `profile_restricted`, zero candidates
ever), `example_creator_m` (`irrelevant`).

---

## 13. What is not working

### Blocked on the operator — no code change fixes these

**1. TikTok Direct Post is ineligible for this product.** The historical API
failure was `HTTP 403 unaudited_client_can_only_post_to_private_accounts`, but an
audit submission alone is not the remedy. TikTok's current Content Sharing
Guidelines exclude arbitrary cross-platform copying and private operator tools;
every TikTok destination in this graph is cross-platform repurposing. Preflight
therefore refuses Direct Post even if `TIKTOK_CLIENT_AUDITED=true`. A separate
creator-facing product for creator-supplied eligible content would need its own
review UI and audit. Lifetime visible TikTok output is **zero**.

The **inbox draft route is the realistic path** and it works end to end: run
`1d9faaa7…` put a real draft in the account on 2026-08-16
(`v_inbox_file~v2.7000000000000000014`), and `video.upload` is on the grant. But
note carefully: that endpoint does **not** write to the app's Drafts folder. It
sends an in-app notification in the **Inbox** tab which the creator taps to
finish. Profile → Drafts stays empty forever. Two drafts are sitting unactioned.

**2. ~~Google OAuth consent screen still in Testing~~ — resolved 2026-09-06.**
Testing-mode refresh tokens expired every 7 days. This caused one lost cycle
(2026-08-12) and one
**week-long outage** (last successful refresh 2026-08-24; every check after
returned `oauth_refresh_rejected` and both supervisors skipped every cycle).
The Google Auth audience now reports `In production`; Branding uses the existing
public policy site at `https://roy-elia.github.io/alcaraz-attack-policies/`, and
`YOUTUBE_OAUTH_CONSENT_IN_PRODUCTION=true` is deployed. The prior token returned
`invalid_grant` from 2026-09-07 until a replacement authorization restored a
`ready` health verdict on 2026-09-11. Google refused scope verification on
2026-09-12 because the app truthfully qualifies as personal use. Keep the
audience in Production, set `YOUTUBE_OAUTH_PERSONAL_USE_ONLY=true`, and leave
`YOUTUBE_OAUTH_SCOPE_VERIFICATION_COMPLETE=false`; the warning remains for new
interactive authorizations, but scope verification is not an operator action
for the current one-owner product. Do not claim external use merely to enter
review. `docs/google-oauth-verification.md` records the decision and the evidence
to retain if the product genuinely expands.

**3. ~~`example_creator_l` is a dead handle~~ — resolved.** `docs/next-steps.md` item 4
still lists it. It has since been removed from both `APPROVED_SOURCE_ACCOUNTS`
and `SOURCE_WATERMARK_CLEANUP_ACCOUNTS`, and the registry has it disabled
(`profile_restricted`, 81 consecutive failures, zero candidates ever). Its rights
grant is still in the ledger but nothing can reach it. Nothing to do; the
`next-steps` entry is stale.

### Broken at the production snapshot

**4. ~~One LaunchAgent cannot discover anything, ever~~ — resolved 2026-09-05.**
`com.alcarazattack.pipeline.youtube-to-tiktok` runs
`--route tiktok_to_youtube --discovery-mode search`. With
`TIKTOK_DISCOVERY_PROVIDER=yt_dlp`, `ScraperService.search_recent_videos` raises
unconditionally:

```
local TikTok discovery supports named profiles only; paid search fallback is disabled
```

`services/scraper.py:1473`. **24 of the 40 lifetime scout failures are this
agent**, and not one search-mode thread has ever reached `scout_completed`. It
burns a cycle every 15 minutes. Because it also owns the sidecars (feedback
worker, dashboard) it cannot simply be unloaded — either switch it to `profiles`
mode with a different account set, or give it a genuinely different job.

This was introduced by the 2026-08-24 remote session, which set the route without
being able to test it locally. `manage_launch_agent.py` now binds both production
labels to their matching routes, defaults discovery to profiles, requires
explicit profile accounts, and never invents cross-platform handles. The invalid
plist was removed; the supported named-profile supervisor owns the sidecars.

**5. Renders fail half the time.** 66 of 131 attempts carried an error. 41 are
`source watermark timing analysis timed out`. The obvious diagnoses were all
eliminated by measurement:

| Hypothesis | Verdict |
|---|---|
| HEVC decodes too slowly | **Wrong** — decode is ~5 % of the cost; H.264 31.6 s vs HEVC 31.6 s over 72 s of footage |
| `geq` after `scale` is slow; reorder | **Wrong** — 1.85 s → 1.28 s, a 1.4× not 10× |
| Raw-video `pipe:1` deadlocks | **Wrong** — `communicate()` drains both pipes |
| Wrong ffmpeg binary / stripped env | **Wrong** — production path 1.58 s, rc=0 |
| CPU contention with a Remotion render | **Wrong** for the sequential await; **right** for machine-wide load |

The timeout that actually fires is `SOURCE_ANALYSIS_TIMEOUT_SECONDS` (raised to
600 live), not `SOURCE_WATERMARK_DETECTION_BUDGET_SECONDS` — raising the latter
makes a timeout strictly *more* likely, because it buys more footage to scan.
A 13-second scan does not blow a 600-second cap; when it does, the box is
contended. The `machine_saturated` pre-gate is the fix, and a bigger number is
not.

Partial mitigations landed: the scan narrows to the window the edit draws from
and retries once; the frame rate was reverted from 60 to 30 (the 60 fps change on
2026-08-14 took median successful render wall-clock from 3.3 min to 23.0 min and
the failure rate from ~23 % to 53 %); a retry was added before discarding.

**6. ~~Nothing alerts on a failed render~~ — resolved.** The graph now emits
`render_failed` separately from `render_completed`, with the watermark-repair
flag in its payload. The operations snapshot reports a seven-day production-only
failure rate and separates render from watermark-removal failures. The scheduler
uses the matching child's structured terminal handoff to send a typed Telegram
alert immediately.

**7. ~~`preflight_failed` carries an empty payload~~ — resolved.** This made 65
dead cycles on 2026-09-04 look identical and causeless; the actual cause was
`required local Ollama model is not installed: qwen2.5:7b`, because the
2026-09-03 disk-full remediation emptied `~/.ollama/models`. Ollama itself was
running and healthy, returning `{"models":[]}`. `preflight_failed` now carries a
bounded, sanitized failure class and message, and the run metadata contains the
same terminal classification.

**8. `scout_failed` payloads were empty too** — 34 of the 40. Commit `d3de5c3`
(2026-09-02) fixed it going forward; the historical rows stay opaque.

**9. Almost every revision is the one that cannot work.** Production has 22
`revision_planned` lifetime, and **20 of them are `source_watermark`** — the one
reason whose repair edits nothing (§18). `plan_revision` returns
`route="render", brief=None`, so unless the template scan finds the mark on the
re-render, ~17 minutes of GPU time returns a byte-identical file. Five runs ended
in `revision_produced_no_change`.

Note for anyone reading the older documents: `docs/next-steps.md` and the
2026-08-24 handoff describe a "revision treadmill" of ~9 revisions per render,
from 425 and 335 event counts. Those counts include the test suite, which writes
403 of the 425 `revision_planned` rows under `thread_id = "local"`. There is no
treadmill. The real problem is narrower and worse: the revision loop is being
spent almost entirely on the one reason least able to use it.

**10. The feedback classifier is polarity-blind.** `classify_feedback` is a regex
keyword matcher: "the watermark is gone now" and "there is a watermark bottom
right" classify identically. This once silently discarded a finished render that
was being *approved*. Fixed for the approve/reject decision — the tapped button
is now authoritative — but categories still feed
`learned_preference_instructions` on `count > 0` regardless of polarity. Never
gate an action on classified prose.

**11. Render temp dirs leak.** Every Remotion render writes ~800 KB per frame to
`/tmp/react-motion-render*`. A killed render orphans them: `terminate_process_tree`
SIGKILLs descendants immediately with a 1.0 s grace, which cannot unlink ~2,000
JPEGs. Measured at ~0.66 GB/day. They are swept now, but read the frame counts
before deleting — 1,950 frames means a complete render killed during stitch,
128 means death in the first seconds. Different failure shapes.

**12. ~~Three failed TikTok candidates are stuck~~ — resolved.**
`docs/next-steps.md` item 7 still lists them. The publish ledger now holds **no**
row outside `success`/`drafted`, and the candidate queue holds only one `expired`
and one `published` YouTube row. They were reconciled. The `next-steps` entry is
stale.

**13. ~~YouTube credit was fixed to unrelated accounts~~ — resolved 2026-09-05.**
The optimizer now binds `source_credit` to the selected account and source
platform. A rights-grant attribution remains a separate licence line.

**14. ~~macOS Vision OCR was dead code on this host~~ — resolved 2026-09-05.**
`SOURCE_CREATOR_TEXT_OCR_ENGINE` now pins the engine; production defaults to
macOS Vision and never changes behavior because Tesseract happens to be installed.

**15. ~~Another creator's finished edit reached the upload page~~ — guarded 2026-09-05.** (2026-08-12, a
Kyrgios/Čilić clip with third-party burned-in captions). Two gates missed it:
`source_looks_preedited` reads title/description metadata and the title said
nothing about a compilation; and `_request_creator_text_confirmation` cleared
genuine creator captions as broadcast furniture. The vision gate samples only
`SOURCE_VISION_FRAME_COUNT=4` frames. Positive caption OCR now prevents the
focused confirmation pass from clearing creator text as broadcast furniture.

**16. Video quality is capped by the sources, not the encoder.** All active
sources are TikTok re-uploads, 2–3 generations from broadcast, best formats
399 k–1597 k. yt-dlp is already picking the best available stream. Output already
runs 5.5–10.4 Mbps at CRF ~18. Raising bitrate only spends bits preserving mush.
`SOURCE_MIN_LONG_EDGE_PIXELS=880` in `.env` is well under the 1280 default and is
how a 720×900 / 356 kbps source got in and was then enlarged 1.5×.

**17. ~~23 live worktrees~~ — pruned 2026-09-06.** Nine clean worktrees whose
heads were already ancestors of `main` were removed. Ten registrations remain
after the remediation worktree is removed: the main checkout, four dirty
worktrees, and five clean worktrees with unmerged commits. None of the latter
groups was discarded.

---

## 14. What still needs operator action

The guarded LaunchAgent topology and code-owned review findings were remediated
on 2026-09-05/06. One recurring human action remains:

1. **Finish Inbox handoffs in TikTok** (§13.1). This is the supported live path
   for the current repurposing product; each upload requires final caption,
   visibility, and publication choices in the TikTok app.

Before changing animated-detector margins, rebuild the private real-media
negative set (§18) and verify every clip digest against known marked sources.
This is calibration evidence, not a reason to weaken the current tested policy.

---

## 15. What is coming

### Designed, not built
- **Borderline-content salvage** (`growth-optimization-plan.md`): crop away
  peripheral editorial text when local analysis proves it does not overlap court,
  players, ball, score or payoff. Bounded at 8 % from one outer edge, re-verified
  on a cropped preview, bound to the approval digest. A creator watermark is
  explicitly *not* salvageable this way.
- **A `scout_failed` payload** worth reading. Partly landed in `d3de5c3`.

### Strategic, further out
- **A separate 60–90 second creator-led analysis format.** TikTok Creator Rewards
  requires original, high-quality, ≥1 minute video. The current 20–45 second
  repurposing route can never qualify. This is a different content product, not a
  setting.
- **Monetization reality check.** YouTube Shorts into YPP needs 1,000 subscribers
  and 10 M valid public Shorts views in 90 days, and YouTube separately reviews
  the channel for reused and non-original content. A rights grant does not make a
  minimally changed repost monetizable. This is the honest ceiling on the current
  format.
- **Real neural inpainting weights** (§6). MPS is available and torch 2.13 sees
  it, but GPU is irrelevant while there is nothing to run on it. Adding LaMa
  weights is a licence decision.
- **Better sources.** The only change that raises the quality floor is sourcing
  footage closer to broadcast (§13.16).

### Deliberately not being done
- Migrating to free always-on hosting. Oracle Cloud Always Free (4 ARM / 24 GB)
  is the only viable option and was assessed and declined on 2026-08-16.
- Raising the frame rate back to 60 — only when renders are not the constraint.
- Hardcoding a trend finding into the optimizer's platform rules. On 2026-08-24
  the trends argued for 9+ word titles and asking questions, against a rule
  measured on 40 videos from the accounts actually being modelled. Cross-channel
  movement is a reason to offer the model a choice, not to overwrite a
  first-party measurement.

---

## 16. History

| Date | Milestone |
|---|---|
| 2026-05-03 | Initial commit |
| 2026-07-08 | Implementation snapshot; self-hosted Remotion render engine; local-file approval and publishing (no CDN); `docs/go-live.md` canary ladder |
| 2026-07-12 | Budget-aware scheduling, Telegram alerts, OAuth refresh, private-first publication controls, quality calibration |
| 2026-07-16 | Hardened discovery/review/rendering; watermark cleanup adapts to source geometry |
| 2026-07-18 | GPU inpainting checkpoint |
| 2026-07-19 | **First publication** (TikTok) |
| 2026-07-24 | Free TikTok profile discovery; YouTube daily-post goal; scene-cut coalescing |
| 2026-07-25 | **First YouTube Short** |
| 2026-07-29 | Large review pass: rights gate enforced everywhere it was documented, primary/backup tiers, source age schedule, unattended failure made visible, credentials stopped being plain `str` |
| 2026-07-30 | Watermark detection by matching the creator's own captured template |
| 2026-08-05 | Metadata budget, grounding fixes, non-H.264 re-encode, segment-length guards |
| 2026-08-06 | Discovery funnel instrument; `docs/next-steps.md` written |
| 2026-08-11 | The big correction day: exhaustion guards rewritten, tournament lists merged, watermark scan bounded by cost, YouTube route pointed at the YouTube channel (12 fetched / 0 usable → 24 fetched / 11 usable), owned-post metrics read from history |
| 2026-08-12 | Funnel taxonomy fixed and guarded end to end; Telegram command surface; weekly report |
| 2026-08-13 | Colour-space and JPEG-quality fixes (BT.601→BT.709); playlist filing; render-sweep collection |
| 2026-08-14 | Reject-with-reason revision loop; TikTok draft route; **60 fps change — a live regression** |
| 2026-08-16 | External uptime ping; competitor capture; recovery from a stranded publish |
| 2026-08-17 | **60 fps reverted to 30**; watermark scan serialized; resource pre-flight; render retry; upscale serialization; subscribe cue added |
| 2026-08-18 | Deep weekly digest (11 TDD tasks); source-mark cover ladder; per-frame footprint; main-checkout edit guard installed; Telegram update-cursor fix |
| 2026-08-20 | Sign-off replaced by the rendered Fusion ProRes/alpha asset |
| 2026-08-23 | Detector blob-run split; clean-plate background rebuild backend |
| 2026-08-24 | Reservation TTL; budget accounting; failed-run alerts name the cause; remote handoff session |
| 2026-08-26 | Reservation TTL wired to the scheduler; reject reason kept |
| 2026-08-31 | Publish unreviewed when the edit moved away from a mark |
| 2026-09-01 | Reject-reason ledger hardened; backend set stopped discarding repairable candidates |
| 2026-09-02 | Battery gate; scout/discovery rejections name their cause; TikTok rehydration retry; trim stopped producing discarded renders |
| 2026-09-03 | Stop re-analyzing sources a hard media gate rejected |
| 2026-09-05 | Preflight failure reason named; sign-off kept off the broadcast scoreline |

---

## 17. How to keep going

### Start every session in a worktree
```bash
./new-worktree.sh <short-name>
```

`~/AlcarazAttackPipeline` is **not a workspace** — launchd runs both
supervisors from it, so editing there changes code that is executing.

This was enforced mechanically under Claude Code by a `PreToolUse` hook at
`.claude/hooks/block-main-checkout-edits.sh`, which denied Edit/Write against the
main checkout and passed anything under `.claude/worktrees/`. **Under Codex there
is no equivalent, so the rule is a convention again** — see
[`docs/codex-migration.md`](codex-migration.md) §3.1 for what to put in its place.
The simplest substitute is to start the session inside the worktree, so the
sandbox's writable root excludes the main checkout.

Two sessions sharing the main checkout on 2026-08-17 produced, in one hour: a
duplicated commit doing the same thing twice, one session committing another's
half-finished files, and a merge conflict on a file both had edited.

### Branch from `main`
`main` is the trunk, the deployed branch and the GitHub default.
`new-worktree.sh` branches from it.

It was an empty "Initial commit" until 2026-09-05 — three worktrees had been cut
from that version and contained no project at all — when it was fast-forwarded to
`claude/review-fixes` and the workflow moved onto it. That branch is retired.
Older documents still name it; read it as `main`.
`claude/pipeline-errors-27f749` is 2 commits ahead of the trunk.

### `runs/` and `.env` resolve against the current directory
- A worktree gets its own `runs/`. Ledgers and audit logs written there do not
  appear in the main checkout. That is the isolation working.
- **Production data lives in the main checkout's `runs/`.** Read it there.
- `new-worktree.sh` symlinks `.env`. Without it a worktree silently falls back to
  defaults and `Settings(extra="ignore")` tells you nothing.

### Do not run the full test suite while the pipeline is rendering
`pytest -q` takes 2–6 minutes at ~350 % CPU on 8 cores. Run repeatedly across a
working day it pushed load averages to 15–30 and very likely caused some of the
render timeouts being diagnosed at the time. That day produced 10 renders and 0
posts. Use targeted test files during pipeline hours; save full runs for when
`pgrep -f renderEdit.mjs` is quiet. A conftest guard requires `.venv/bin/python`
(3.11).

### Before claiming anything is fixed
`ruff check .` and the full suite both green. Then check
[`docs/field-notes.md`](field-notes.md) before re-deriving a measurement —
several expensive findings live there, including which watermark timeout actually
fires and why raising it is wrong.

### Reading the system when something is wrong
1. `manage_launch_agent.py status` — are the agents up?
2. `diagnose.py` — one read-only pass over every dependency.
3. If cycles exit 21 with no stage events: read
   `runs/.alcaraz-attack-pipeline-audit/<thread>/latest_state.json` `logs[-1]`
   **first**, not `events.jsonl`. Then `ollama list`.
4. The funnel query in §9 for discovery, the audit event counts for everything
   downstream.
5. Filter `thread_id != "local"` on anything from the audit store.

### Fast orientation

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

### Zero-cost verification

```bash
.venv/bin/python simulate_pipeline.py --local-llm
.venv/bin/python supervisor.py --dry-run -- --accounts example_creator_a
.venv/bin/python run_pipeline.py --accounts example_creator_a \
  --route youtube_to_tiktok --preflight-only
```

None of these discover, render, message Telegram, or publish.

### Making a change safely
The repo's own working style, visible in `docs/specs/` and `docs/plans/`: write the design
first, break it into TDD tasks, then build. Commit messages describe the
behaviour change in plain language ("Stop the trim producing renders the pipeline
then throws away"), not the mechanism. Name every file in a commit — `git add -u`
once swept 11 unrelated files and two deletions into a commit about the budget.

---

## 18. Traps that have already cost time

Each of these has produced at least one wrong conclusion.

- **Exit 21 is not a preflight code.** It is `EXIT_PIPELINE_ERROR`, the fallback
  for any FAILED run, and it has covered render failures, preflight refusals,
  OAuth rejections and scout crashes simultaneously.
- **`pipeline_completed` has two writers with different meanings.**
`run_pipeline.py` writes it with
  payload `completed_without_interrupt` — meaning the run finished without ever
  reaching approval. `approval_worker.py` writes it with payload `approved` —
  meaning the worker resumed the graph and it ran to the end. The event type
  alone will mislead.
- **The audit trail is at `runs/.alcaraz-attack-pipeline-audit/<thread>/`**,
  relocated by `dedicated_storage_path`, not at the configured `runs/` path. A
  diagnostic checking the un-redirected path reports things missing that are
  present.
- **`runs/last_discovery_reasons.json` is not evidence about the funnel.** It is
  a single overwritten child-to-scheduler terminal handoff. Use the counted
  discovery-funnel ledger for trends, and require matching thread and exit code
  before attributing the handoff to a supervisor cycle.
- **Compare file mtimes against `observed_at`** before concluding anything from a
  ledger. A corrected recorder reaching the live tree at 13:02 UTC cannot explain
  rows written at 11:56.
- **Historical `render_completed` rows can include failures.** New runs emit
  `render_failed` separately. The operations snapshot checks old rows for an
  `error_message` instead of interpreting the event name as success.
- **Three benchmarks of the watermark scan all landed at ~1.6 s and all used the
  wrong input** — a finished render or a cleanplate, never a real cached
  download. That mistake was made three times.
- **Validate a detector by injecting a synthetic mark**, not only against a known
  one. A gate tuned to thin outlined text silently dropped bold text while the
  known-mark control still passed.
- **A single-video check cannot establish "no watermark".** One three-second mark
  past 17 s is invisible to a clip that ends at 13 s. Four accounts previously
  cleared as unmarked turned out to carry marks.
- **`<OffthreadVideo>` takes the width of whatever encloses it**, whatever
  `style.width` says. Setting an explicit pixel width drew the sign-off at 0.63 of
  its intended size, off-centre, with no error. Size the *parent*.
- **The frame rate is declared twice** — `_RENDER_FPS` in `services/renderer.py`
  and `ALCARAZ_EDIT_FPS` in `watermark/src/AlcarazEdit.tsx`. They are pinned
  together by `tests/test_render_fps_coupling.py`; changing one alone puts the
  sign-off at the wrong moment on every video without failing anything else.
- **`SOURCE_WATERMARK_CLEANUP_ACCOUNTS` membership suppresses the
  foreign-watermark rejection.** Adding a captioned-narrative creator to it admits
  sources that should be rejected.
- **A `source_watermark` rejection edits nothing.** `plan_revision` returns
  `route="render", brief=None`, so the only thing that can make the re-render
  differ is the template scan finding the mark. A drifted template returns a
  byte-identical file after ~17 minutes of render. Reviewer-named seconds cannot
  rescue it — timing says *when*, a repair needs *where*.
- **`git stash` is shared across all worktrees.** Use a WIP commit, or
  `git stash push -u -m "<unique-tag>"` and `apply <sha>`, never bare `pop`.
- **zsh needs quoted globs**: `grep -r --include="*.py"`, not `--include=*.py`.
- **Do not merge `claude/alcaraz-pipeline-render-limits-n0gunf`.** Its base is far
  behind (656 tests vs 1,686); it conflicts across eight files and drags back old
  versions of rewritten code. Use single-file `git checkout origin/<branch> -- <file>`.
- **Do not edit the LaunchAgents with `uninstall` + `install`.** That regenerates
  the plists from defaults and previously pointed both agents at dead handles.
  Use `install` with explicit `--route`, `--discovery-mode`, `--accounts` and
  `--no-sidecars` for the second route, then confirm with
  `plutil -extract ProgramArguments json -o - <plist>`.
- **Handle drift is per platform.** `example_creator_a` is a live TikTok handle that
  404s on YouTube, where the channel is `example_creator_b`. The alias map in
  `run_pipeline.py` exists for exactly this.
- **Two supervisors fight over port 8787.** The secondary must run
  `--no-sidecars`, or the loser respawns a dying dashboard every cycle.
- **`SCHEDULER_TIMEZONE` in `.env` still reads `Asia/Nicosia` with a transition
  pair.** It is functionally permanent-Toronto and resolves correctly; folding it
  means setting `SCHEDULER_TIMEZONE=America/Toronto` and deleting **both**
  transition lines, since the validator rejects `after == base`.
- **When EST starts 2026-11-01** the posting window becomes 22:00–01:00 UTC, so
  the UTC-day discovery budget resets mid-window at 19:00 EST. The post cap counts
  from local midnight, so visible posting stays 1/day; worst case is extra
  discovery spend in the 19:00–20:00 EST hour.

---

## Related documents

- [`AGENTS.md`](../AGENTS.md) — working rules for this repository, canonical
  (`CLAUDE.md` points at it)
- [`docs/field-notes.md`](field-notes.md) — measured findings that are expensive
  to re-derive; check before investigating anything
- [`docs/codex-migration.md`](codex-migration.md) — what the assistant harness
  provided and what replaces it
- [`README.md`](../README.md) — feature-level user documentation
- [`docs/go-live.md`](go-live.md) — the staged mock-to-live canary ladder
- [`docs/next-steps.md`](next-steps.md) — open work with full measurement notes
- [`docs/growth-optimization-plan.md`](growth-optimization-plan.md) — supply,
  retention and monetization strategy
- [`docs/archive/2026-08-24-session-handoff.md`](archive/2026-08-24-session-handoff.md) — the
  remote-session handoff that set the current LaunchAgent configuration
- [`docs/private-backups.md`](private-backups.md) — encrypted backup recovery
The measurement records this document draws on were moved into
[`docs/field-notes.md`](field-notes.md) on 2026-09-05; they previously lived in an
assistant-specific store outside the repository.
