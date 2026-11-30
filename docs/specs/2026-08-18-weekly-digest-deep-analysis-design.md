---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Weekly digest: deep analysis and a readable report

> Note: examples in this document come from the tennis version (AlcarazAttackPipeline) that Six Star was adapted from.

Status: approved 2026-08-18, not yet implemented.

## Problem

The weekly digest is 1,062 characters of terse lines. It reports what happened
and almost nothing about what to do next, and the parts that could advise are
compressed to fit one Telegram message. Two examples of what the reader cannot
currently learn: which of the niche's winning title patterns our own posts are
missing, and whether a post underperformed because it ran long.

Meanwhile both intelligence stores hold far more than the digest reads.
`competitor_videos` has 206 rows across 7 channels with titles, descriptions,
tags, durations, dimensions and engagement counts. `youtube_performance_snapshots`
has per-post retention, average view duration, watch time and subscribers gained.

The goal is a digest that says what to change and shows the numbers behind it.

## Delivery

Telegram's hard limit is 4,096 characters. A deep report with per-video tips
runs 5,000-15,000. The digest also runs unattended from launchd
(`com.alcarazattack.digest.weekly`, Mondays 09:00 local), so everything must be
produced by Python with no model and no operator in the loop.

Therefore: **Telegram receives a short summary; the deep report is a
self-contained HTML file sent as a Telegram document.**

Rejected alternatives. One richer message forces the analysis back under 4,096
and defeats the point. Several sequential messages give more room but are a wall
of notifications and cannot hold a table.

## Architecture

Four units, each testable alone.

- `services/digest_analysis.py` — pure functions over already-loaded data, one
  per lever. No I/O, no store construction. Each returns `Finding` values.
- `services/digest_report.py` — loads the stores, calls the analysis, composes
  `DeepReport`.
- `services/digest_html.py` — renders `DeepReport` to one HTML string.
- `services/telegram.py` — gains `send_document`, following the multipart
  pattern `sendVideo` already uses at line 307.

`services/weekly_digest.py` keeps its existing job, the short message, and gains
the top actions. It is 366 lines already; the analysis lives outside it so
neither file has to hold both the short-form and long-form concerns.

`digest_worker.py --send` writes the HTML to
`runs/weekly-digest-<YYYY-MM-DD>.html`, sends the summary, then sends the file.

### Data model

```python
@dataclass(frozen=True, slots=True)
class Finding:
    lever: str            # "titles" | "duration" | "hook" | "sources" | "trend"
    headline: str         # one line, plain language
    evidence: str         # the numbers that justify it, with units
    action: str           # what to do differently
    samples: int          # how many observations stand behind it
    thin: bool            # True when below this lever's minimum sample

@dataclass(frozen=True, slots=True)
class VideoReview:
    video_id: str
    title: str
    views: int
    retention: float | None          # average_view_percentage
    retention_delta: float | None    # points above/below our own median
    duration_seconds: float | None
    hook_text: str | None
    origin_account: str | None
    tips: tuple[Finding, ...]        # at most MAX_TIPS_PER_VIDEO

@dataclass(frozen=True, slots=True)
class DeepReport:
    period_start: date
    period_end: date
    generated_at: datetime
    actions: tuple[Finding, ...]     # at most MAX_SUMMARY_ACTIONS
    videos: tuple[VideoReview, ...]
    channels: tuple[ChannelProfile, ...]
    patterns: tuple[PatternScore, ...]
    rising: tuple[Finding, ...]
    fading: tuple[Finding, ...]
    limits: tuple[str, ...]          # what this week's data cannot support
```

`ChannelProfile` and `PatternScore` are reused from
`services/competitor_intelligence.py` rather than redefined.

## What the data supports, and what it does not

Stated here because two rules are narrower than they first appear.

**No view history.** `competitor_videos` keeps one row per video and overwrites
`view_count` on each capture, so view velocity is unavailable. "Trend" therefore
means recency cohorts — what performs in recent uploads versus older ones within
the same channel — and the report must label it that way, never as growth.

**Our hashtags are not persisted.** Neither `publish_attempts` nor
`youtube_performance_snapshots` stores the hashtags the optimizer generated;
both keep only `metadata_title` and `hook_text`. So title features compare on
both sides, and hashtags are reported as a niche recommendation only. The report
must not claim to know which hashtags we used. Persisting them would close this
gap and is listed under Future work.

**No retention curve.** Only `average_view_percentage` exists, not per-second
retention, so hook findings are correlation between hook text and a whole-video
average. The wording must not imply the hook caused a drop-off at a timestamp.

## Analysis rules

All thresholds are module constants. Existing constants are reused by name.

### Shared definitions

**Within-channel view ratio.** A competitor video's `view_count` divided by the
median `view_count` of its own channel. Channels with fewer than
`MIN_CHANNEL_VIDEOS` (5) videos are excluded, as are channels whose median is
zero. This is the ratio `rank_patterns` already uses, and R1, R2 and R5 all
mean this when they say ratio. It strips out channel size, leaving the part
attributable to the video's own choices.

**The owned set.** Our posts come from `performance.snapshots(window_hours=24)`,
the same call the current digest makes. Note this returns every 24-hour
snapshot the store holds, not only the report period. Two distinct uses follow:

- *Baseline* — medians (retention, duration) are computed over the whole owned
  set, because a wider baseline is a better comparison.
- *Reviewed* — `DeepReport.videos` contains only posts whose `published_at`
  falls inside the report period, so the report stays bounded as history grows.

The report states both counts, so a reader can see that a post is being judged
against a baseline larger than the week.

### R1 Title patterns (lever `titles`)

Take `rank_patterns(videos, limit=MAX_REPORTED_PATTERNS)`, which already scores a
pattern by the median ratio of a video's views to its own channel's median and
requires `MIN_PATTERN_SAMPLES` (3). Derive our own posts' title features with
`title_features(metadata_title)`.

Report which of the ranked `title:*` patterns our posts in the window carry.
Per video, the tip names ranked title patterns its own title lacks, highest
multiplier first. `hashtag:*` patterns are reported in the competitor section as
recommendations, never as coverage.

### R2 Clip length (lever `duration`)

Bucket competitor videos by `duration_seconds` into 0-15, 15-25, 25-35, 35-60
and 60+ seconds. For each bucket with at least `MIN_BUCKET_VIDEOS` (5), compute
the median within-channel view ratio, reusing R1's ratio definition. The winning
band is the bucket with the highest median ratio.

Compare our median `duration_seconds` against that band. A video whose duration
falls outside the winning band and whose retention is below our median gets a
tip naming the band and both numbers.

### R3 Hook and opening (lever `hook`)

Split our snapshots at our own median `average_view_percentage`. A post below
the median with a non-empty `hook_text` gets a tip quoting its hook and its
retention against the median, phrased as an association to review rather than a
demonstrated cause.

Suppressed entirely when fewer than `MIN_OWNED_POSTS_FOR_CONFIDENCE` (8) mature
posts exist, which is the constant the digest already uses for exactly this.

### R4 Source selection (lever `sources`)

Group our snapshots by `origin_account`. For accounts with at least
`MIN_ACCOUNT_POSTS` (2) posts, compute median retention and median views. Report
the best and worst accounts with their medians and counts, and recommend the
scout favour the best. Accounts below the minimum are listed as "too few posts
to judge" rather than ranked.

### R5 Trends (lever `trend`)

Split competitor videos by `published_on` into recent (within `TREND_RECENT_DAYS`,
30, of `generated_at`) and older. Run the R1 ratio within each cohort separately.
A pattern earns a rising or fading verdict only when it has at least
`MIN_PATTERN_SAMPLES` (3) videos in *both* cohorts; otherwise it is omitted, and
if no pattern qualifies the section says so.

Rising means the recent median ratio exceeds the older one; fading is the
reverse. Both report the two ratios and both sample sizes.

### New constants

```python
TREND_RECENT_DAYS = 30
MIN_BUCKET_VIDEOS = 5
MIN_ACCOUNT_POSTS = 2
MAX_TIPS_PER_VIDEO = 3
MAX_SUMMARY_ACTIONS = 3
MAX_SUMMARY_VIDEOS = 5   # replaces the literal [:5] in _owned_section
DURATION_BUCKETS = ((0, 15), (15, 25), (25, 35), (35, 60), (60, None))
```

## Honesty guardrails

These are requirements, not preferences.

1. Every `Finding` carries `samples`. Below its lever's minimum, the choice
   between omitting and marking is fixed per lever rather than left to taste:
   R1, R2 and R5 omit, because a pattern or duration band with too few videos
   is indistinguishable from noise and naming it invites acting on it. R3 and
   R4 emit with `thin=True`, because they describe our own posts, where the
   reader needs to see the post exists even when the sample cannot support a
   verdict. Anything with `thin=True` renders behind an explicit marker.
2. When a lever has no qualifying data, the report states that in words. It
   never omits the section silently and never substitutes a generic tip.
3. Findings cite numbers with units. "day-1 retention 61%", not "retention 61".
4. No finding asserts causation. R3 and R5 in particular describe association.
5. `MIN_OWNED_POSTS_FOR_CONFIDENCE` (8) governs owned-post claims, as it does in
   the current digest. Below it, owned-post findings are marked provisional.

## Telegram summary

HTML parse mode. Structure, in order:

1. `Weekly digest - <start> to <end>`
2. **Do this week** — up to `MAX_SUMMARY_ACTIONS` action lines from
   `DeepReport.actions`, each one line.
3. **Published** — the existing throughput lines plus the drafts-waiting line.
4. **Your posts** — median day-1 retention, then one line per post exactly as
   today: views, retention, truncated title, for the `MAX_SUMMARY_VIDEOS` (5)
   most recent by `published_at`. The existing provisional note below
   `MIN_OWNED_POSTS_FOR_CONFIDENCE` stays. When the period holds more posts
   than the cap, a final line names the remainder and points at the report.

   These lines stay in the message rather than moving into the attachment: the
   message has to be readable on its own, because a file you have not opened
   yet is not a digest. The report repeats them with the tips attached.

   The cap is currently the literal `[:5]` in `_owned_section`; it becomes a
   named constant as part of this work, since the summary now has to reason
   about what it dropped.
5. **What failed** — the existing reliability line.
6. A closing line naming the attached report.

Labels are plain language with units. The existing budget mechanism in
`DigestReport.as_message` still applies, so the message stays under 4,096 by
dropping lowest-priority sections; "Do this week" carries the highest priority
so it is the last thing dropped.

## HTML report

One file, inline CSS, no external requests, so it opens offline and preserves
the property asserted by `test_digest_reads_no_network`. Sections:

1. Header — period, generation time.
2. This week's actions — the same findings as the summary, with evidence.
3. Your posts — one block per video from `VideoReview`, showing views, retention
   and its delta against our median, duration, hook, origin account, then tips.
4. Competitors — `ChannelProfile` rows, then ranked patterns with multiplier,
   sample count and channel count.
5. Trends — rising and fading, each with both cohorts' ratios and sizes.
6. Method and limits — what each number means and the three limitations above,
   so a reader can tell a measurement from an inference.

Competitor titles and descriptions are untrusted third-party text. Everything
interpolated into the HTML is escaped.

## Transport

`send_document(path, caption)` on the Telegram service, multipart, mirroring
`sendVideo`. Same redaction and error handling as the existing senders: a
transport failure is logged and does not fail the digest, because the summary
has already been delivered and the report is a convenience on top of it.

## Testing

- Unit tests per rule (R1-R5) over synthetic data, each covering the qualifying
  case and the thin-evidence case.
- R5 specifically: a pattern qualifying in only one cohort is omitted.
- The summary stays under 4,096 characters against a dataset large enough to
  overflow it, and "Do this week" survives the drop.
- The summary still carries per-video lines, capped at `MAX_SUMMARY_VIDEOS`,
  and names the remainder when the period holds more. This is asserted rather
  than assumed, because the message being readable without opening the
  attachment is the reason the lines are there.
- The HTML contains no `http://` or `https://` asset reference and escapes a
  competitor title containing `<script>`.
- `build_digest` still reads no network, extending the existing test to the new
  path.
- `digest_worker --send` sends the summary and the document; a document failure
  still exits 0.

## Out of scope

Changing what is captured, any new scraping, and the competitor capture
schedule. This reads what the stores already hold.

## Future work

Two small changes would widen the analysis later, both out of scope here:
persisting the optimizer's hashtags so R1 can measure our own hashtag coverage,
and appending view counts per capture so trends can measure velocity instead of
recency cohorts.
