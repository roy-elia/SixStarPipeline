---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Growth Optimization Plan

## Scope and success criteria

The pipeline can improve supply, retention, continuity, and metadata quality, but
it cannot guarantee platform eligibility or reach. YouTube currently requires
1,000 subscribers and 10 million valid public Shorts views in 90 days for the
Shorts route into YPP. YouTube also reviews the channel for reused and
non-original content; a rights grant alone does not make a minimally changed
repost monetizable.

TikTok Creator Rewards is a different content product from the current 20-45
second repurposing route. Qualifying reward videos must be original,
high-quality, and at least one minute long. Build a separate 60-90 second,
creator-led analysis format before treating Creator Rewards as a revenue target.

Official references:

- https://support.google.com/youtube/answer/72851
- https://support.google.com/youtube/answer/12504220
- https://support.tiktok.com/en/business-and-creator/creator-rewards-program/creator-rewards-program

## Phase 1: rights-safe supply expansion

The configured YouTube search set now covers:

1. Carlos Alcaraz highlights, rallies, points, and Shorts.
2. Jannik Sinner highlights, rallies, points, and Shorts.
3. Alcaraz-Sinner match points and hot shots.
4. Tennis point-of-the-match footage with crowd reaction.
5. ATP/WTA rally winners and match points.

The search is bounded to five operator-controlled queries and six metadata
results per query. Every result still passes deduplication, duration, motion,
local vision, rights-ledger, and publication-history gates.

Do not automatically add discovered accounts to `APPROVED_SOURCE_ACCOUNTS`.
Discovery and authorization remain separate:

1. Discover candidate accounts from bounded metadata-only search.
2. Review recurring relevance and source quality in the source registry.
3. Obtain and verify a rights document covering the exact route, territory,
   derivative editing, commercial use, audio, and graphics.
4. Add the evidence with `manage_rights.py`.
5. Add the normalized account with `manage_sources.py`.
6. Run a private canary before public scheduling.

### Borderline-content salvage

Persistent editorial text can be salvaged only when local analysis proves it is
confined to a peripheral top or bottom band and does not overlap the court,
players, ball, score, or point payoff. The eventual typed crop plan should
contain the edge, crop percentage, affected timestamps, and vision evidence.

The crop must remove no more than eight percent from one outer edge. Re-run local
vision on a cropped preview, preserve source geometry with contain/letterbox
framing, and show the exact result in Telegram. Bind the crop plan to the
approval digest. If the recheck fails, substitute a clean rights-cleared source
or reject it. A creator watermark is not a salvageable text overlay and must
follow the existing rights-gated cleanup or clean-source path.

## Phase 2: retention and feedback

The strategist now:

- Requires a grounded three-to-seven-word hook.
- Leads with a visible player or source-supported tennis action.
- Rejects generic hype, unsupported outcomes, fake scores, and unknown players.
- Preserves the complete approved action window.
- Uses at most one payoff replay after relevant edit feedback.

The optimizer now front-loads the searchable player/action and uses concise
YouTube titles. It receives only deterministic aggregate feedback rules, never
raw Telegram prose.

The YouTube title rule is measured, not chosen: across 40 videos from the two
reference accounts, the median title is 4-5 words, 18 of 20 name a player, 40 of
40 end in a single trailing emoji, and none asks a question. An earlier draft of
this document described the optimizer as asking a question; the measurement
replaced that, and the prompt has said "never ask a question" since.

Telegram feedback is stored privately in SQLite as decisions plus bounded
categories. Typography, duration, and replay preferences are converted into
strict Pydantic guidance. This is local prompt adaptation, not silent model
weight training. Review data remains too sparse to claim statistically reliable
hook-form learning; introduce creative feature vectors and balanced support
thresholds before performing A/B preference attribution.

## Phase 3: Montreal schedule transition

The production environment is configured to use:

```dotenv
SCHEDULER_TIMEZONE=Asia/Nicosia
SCHEDULER_TIMEZONE_AFTER_TRANSITION=America/Toronto
SCHEDULER_TIMEZONE_TRANSITION_AT=2026-08-25T04:00:00Z
SCHEDULER_POSTING_WINDOW_START=17:00
SCHEDULER_POSTING_WINDOW_END=20:00
```

`2026-08-25T04:00:00Z` is midnight in Montreal on August 25. The scheduler,
queue dispatcher, Telegram queue notice, operational status, daily post cap,
and same-day rejection filter resolve the effective timezone dynamically.
Daylight-saving transitions are handled by `ZoneInfo`. Monetary run-budget
ceilings intentionally continue to reset on UTC days.

Restart the LaunchAgent after deploying these changes so its long-running
process reloads `.env`.

## Production measurement

Track each published asset at mature intervals and optimize primarily for:

- Average percentage viewed and average view duration.
- Replays/loops and early swipe-away rate.
- Qualified comments, shares, and subscriptions per view.
- Source account and visible moment type.
- Actual hook delivery, duration bucket, replay use, and typography placement.

Do not promote a learned creative rule from raw views alone. Require unique
assets, mature analytics, balanced positive/negative evidence, and a bounded
effect size.

## Acting on the weekly digest

`digest_worker.py` renders the digest; nothing in it changes the pipeline. Two
paths carry a finding into the running system, and which one applies depends on
what the digest itself decided the finding was worth.

**"Do this week" findings are configuration.** `_summary_actions` only promotes a
finding here after it clears its lever's own bar — a source ranking needs two
accounts, a 10-point retention gap, and eight measured posts before it is said
out loud. Apply these deliberately, one knob at a time.

The scout's account list is *pooled* before ranking, so reordering `--accounts`
applies nothing. `PREFERRED_SOURCE_ACCOUNTS` is the knob that acts on a
per-account finding. It sits in `source_quality_sort_key` below every per-video
signal and above the engagement tail: it separates candidates the per-clip
signals already called equal, and never promotes a visibly worse clip. If a
future digest argues the account effect should outrank clip quality, move the
term above `source_viral_potential_score` — deliberately, and with the reason
written down, because that is the placement that can cost a render on a weaker
source.

**Trend findings are context, not configuration.** The rising/fading section
compares competitor cohorts against each other, and the digest deliberately does
not promote it into "Do this week". `NICHE_TREND_GUIDANCE_ENABLED` passes that
same reading to Agent 4 with its evidence attached, positioned after the naming
limits and before the platform rules so both still bind it. The model may use a
rising pattern to choose between phrasings the source already supports; it may
not use one to widen what it is allowed to name.

Do not hardcode a trend finding into the platform rules. On 2026-08-24 the
trends argued for 9-plus-word titles and for asking a question, against a
prompt rule measured on 40 videos from the two reference accounts. The trend
sample was 21 recent uploads for the length claim and 4 for the question, drawn
from other channels; the prompt rule was measured on the accounts being
modelled. Cross-channel movement is a reason to offer the model a choice, not a
reason to overwrite a first-party measurement.
