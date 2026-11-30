---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Weekly Digest Deep Analysis Implementation Plan

> Note: examples in this document come from the tennis version (AlcarazAttackPipeline) that Six Star was adapted from.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Turn the weekly digest from a report of what happened into one that says what to change, backed by measured rules, delivered as a short Telegram message plus a self-contained HTML report attached as a document.

**Architecture:** A new pure-analysis module holds the vocabulary (`Finding`, `VideoReview`) and five rule functions over already-loaded data with no I/O. A report module loads the stores and composes a `DeepReport`. An HTML module renders it. `services/telegram.py` gains `send_document`; `weekly_digest.py` keeps the short message and gains an actions section; `digest_worker.py` writes the file and sends both.

**Tech Stack:** Python 3.11, pytest, SQLite via existing store classes, httpx multipart for Telegram, stdlib `html.escape` for rendering. No new dependencies.

**Spec:** `docs/specs/2026-08-18-weekly-digest-deep-analysis-design.md`

---

## File Structure

- Create `services/digest_analysis.py` — constants, `Finding`, `VideoReview`, the shared ratio helper, and rules R1-R5. Pure: takes loaded data, returns findings, touches no store and no network.
- Create `services/digest_report.py` — `DeepReport` and `build_deep_report`, the only place that reads stores for this feature.
- Create `services/digest_html.py` — `render_html(report)`, one self-contained document.
- Create `tests/test_digest_analysis.py`, `tests/test_digest_report.py`, `tests/test_digest_html.py`.
- Modify `services/telegram.py` — add `send_document`.
- Modify `services/weekly_digest.py` — actions section, `MAX_SUMMARY_VIDEOS`, remainder line.
- Modify `digest_worker.py` — write the HTML, send summary then document.
- Modify `tests/test_weekly_digest.py`, `tests/test_digest_worker.py` as noted per task.

Run the whole suite from the worktree, never the main checkout:
`~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/ -q`

---

### Task 1: Analysis vocabulary and the shared ratio helper

Everything downstream measures against the within-channel view ratio, so it lands first and alone.

**Files:**
- Create: `services/digest_analysis.py`
- Test: `tests/test_digest_analysis.py`

- [ ] **Step 1: Write the failing test**

```python
"""Measured rules behind the weekly digest's advice."""

from __future__ import annotations

from services.competitor_intelligence import CompetitorVideo
from services.digest_analysis import within_channel_ratios


def _video(video_id: str, channel: str, views: int, **kwargs) -> CompetitorVideo:
    return CompetitorVideo(
        video_id=video_id,
        channel_id=channel,
        channel_title=channel,
        channel_followers=1000,
        title=kwargs.get("title", "a title"),
        description=kwargs.get("description", ""),
        tags=kwargs.get("tags", ()),
        duration_seconds=kwargs.get("duration_seconds", 20.0),
        view_count=views,
        like_count=10,
        comment_count=1,
        published_on=kwargs.get("published_on", "20260801"),
    )


def test_ratio_is_views_over_the_channels_own_median() -> None:
    videos = [_video(f"v{i}", "c1", views) for i, views in enumerate((10, 20, 30, 40, 50))]

    ratios = within_channel_ratios(videos)

    # Median of the five is 30: v2 sits exactly on it, and v4's 50 views run 1.67x.
    assert ratios["v2"] == 1.0
    assert ratios["v4"] == 50 / 30


def test_a_channel_too_small_to_have_a_median_is_excluded() -> None:
    """Four videos cannot establish what normal looks like for a channel."""

    videos = [_video(f"v{i}", "small", 100) for i in range(4)]

    assert within_channel_ratios(videos) == {}


def test_a_channel_with_no_views_is_excluded_rather_than_dividing_by_zero() -> None:
    videos = [_video(f"v{i}", "zero", 0) for i in range(5)]

    assert within_channel_ratios(videos) == {}
```

- [ ] **Step 2: Run test to verify it fails**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_digest_analysis.py -q`
Expected: FAIL, `ModuleNotFoundError: No module named 'services.digest_analysis'`

- [ ] **Step 3: Write minimal implementation**

```python
"""Measured rules that turn the digest's data into advice.

Pure by construction: every function here takes already-loaded records and
returns findings. Nothing opens a store, and nothing reaches the network, so
each rule is testable on a handful of synthetic rows.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from dataclasses import dataclass
from typing import Sequence

from services.competitor_intelligence import (
    MIN_CHANNEL_VIDEOS,
    CompetitorVideo,
)


#: How recent a competitor upload must be to count as the current cohort.
TREND_RECENT_DAYS = 30
#: A duration band needs this many videos before its median means anything.
MIN_BUCKET_VIDEOS = 5
#: An origin account needs this many of our posts before it is ranked.
MIN_ACCOUNT_POSTS = 2
MAX_TIPS_PER_VIDEO = 3
MAX_SUMMARY_ACTIONS = 3
DURATION_BUCKETS: tuple[tuple[int, int | None], ...] = (
    (0, 15),
    (15, 25),
    (25, 35),
    (35, 60),
    (60, None),
)


@dataclass(frozen=True, slots=True)
class Finding:
    """One measured observation and the change it argues for.

    `evidence` carries the numbers with units so a reader can check the claim,
    and `samples` carries what it rests on. `thin` marks a finding kept for
    visibility even though its sample cannot support a verdict.
    """

    lever: str
    headline: str
    evidence: str
    action: str
    samples: int
    thin: bool = False


def within_channel_ratios(
    videos: Sequence[CompetitorVideo],
) -> dict[str, float]:
    """Map each video id to its views over its own channel's median views.

    Dividing by the channel's own median is the whole idea: it removes how big
    the channel is and leaves the part plausibly attributable to the video's own
    choices. Ranking raw views instead just rediscovers which channels are large.
    """

    by_channel: dict[str, list[CompetitorVideo]] = defaultdict(list)
    for video in videos:
        by_channel[video.channel_id].append(video)

    ratios: dict[str, float] = {}
    for channel_videos in by_channel.values():
        if len(channel_videos) < MIN_CHANNEL_VIDEOS:
            continue
        median_views = statistics.median(
            video.view_count for video in channel_videos
        )
        if median_views <= 0:
            continue
        for video in channel_videos:
            ratios[video.video_id] = video.view_count / median_views
    return ratios
```

- [ ] **Step 4: Run test to verify it passes**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_digest_analysis.py -q`
Expected: PASS, 3 passed

- [ ] **Step 5: Commit**

```bash
git add services/digest_analysis.py tests/test_digest_analysis.py
git commit -m "Measure a competitor video against its own channel, not the field"
```

---

### Task 2: R2 duration band

Done before R1 because it needs only the ratio helper, so it exercises Task 1 immediately.

**Files:**
- Modify: `services/digest_analysis.py`
- Test: `tests/test_digest_analysis.py`

- [ ] **Step 1: Write the failing test**

Append to `tests/test_digest_analysis.py`:

```python
from services.digest_analysis import duration_finding


def _band_videos() -> list[CompetitorVideo]:
    """Five short videos that beat their channel, five long ones that lose."""

    videos: list[CompetitorVideo] = []
    for index in range(5):
        videos.append(
            _video(f"short{index}", "c1", 300, duration_seconds=12.0)
        )
        videos.append(
            _video(f"long{index}", "c1", 50, duration_seconds=45.0)
        )
    return videos


def test_the_winning_duration_band_is_the_one_with_the_best_median_ratio() -> None:
    finding = duration_finding(_band_videos(), our_median_duration=45.0)

    assert finding is not None
    assert "0-15s" in finding.headline
    assert "45" in finding.evidence
    assert finding.samples == 5
    assert finding.thin is False


def test_no_duration_band_is_claimed_without_enough_videos() -> None:
    """Four videos in a bucket is noise; naming it invites acting on noise."""

    videos = [_video(f"v{i}", "c1", 300, duration_seconds=12.0) for i in range(4)]
    videos.extend(_video(f"w{i}", "c1", 50, duration_seconds=45.0) for i in range(4))

    assert duration_finding(videos, our_median_duration=45.0) is None


def test_no_finding_when_we_already_sit_in_the_winning_band() -> None:
    """Advice to keep doing what you do is noise dressed as advice."""

    assert duration_finding(_band_videos(), our_median_duration=12.0) is None
```

- [ ] **Step 2: Run test to verify it fails**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_digest_analysis.py -q`
Expected: FAIL, `ImportError: cannot import name 'duration_finding'`

- [ ] **Step 3: Write minimal implementation**

Append to `services/digest_analysis.py`:

```python
def _bucket_for(duration: float) -> tuple[int, int | None] | None:
    for low, high in DURATION_BUCKETS:
        if duration >= low and (high is None or duration < high):
            return (low, high)
    return None


def _band_label(bucket: tuple[int, int | None]) -> str:
    low, high = bucket
    return f"{low}s+" if high is None else f"{low}-{high}s"


def duration_finding(
    videos: Sequence[CompetitorVideo],
    *,
    our_median_duration: float | None,
) -> Finding | None:
    """Name the duration band that wins in the niche, when ours is not it."""

    if our_median_duration is None:
        return None
    ratios = within_channel_ratios(videos)
    buckets: dict[tuple[int, int | None], list[float]] = defaultdict(list)
    for video in videos:
        ratio = ratios.get(video.video_id)
        if ratio is None or video.duration_seconds is None:
            continue
        bucket = _bucket_for(video.duration_seconds)
        if bucket is not None:
            buckets[bucket].append(ratio)

    eligible = {
        bucket: statistics.median(values)
        for bucket, values in buckets.items()
        if len(values) >= MIN_BUCKET_VIDEOS
    }
    if not eligible:
        return None

    best = max(eligible, key=lambda bucket: eligible[bucket])
    if _bucket_for(our_median_duration) == best:
        return None

    return Finding(
        lever="duration",
        headline=f"The {_band_label(best)} band wins in your niche",
        evidence=(
            f"{_band_label(best)} videos run {eligible[best]:.2f}x their own "
            f"channel median across {len(buckets[best])} videos; your posts "
            f"median {our_median_duration:.0f}s"
        ),
        action=f"Cut the next edit into the {_band_label(best)} band",
        samples=len(buckets[best]),
    )
```

- [ ] **Step 4: Run test to verify it passes**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_digest_analysis.py -q`
Expected: PASS, 6 passed

- [ ] **Step 5: Commit**

```bash
git add services/digest_analysis.py tests/test_digest_analysis.py
git commit -m "Name the clip length that wins, and only when ours is not it"
```

---

### Task 3: R1 title pattern coverage

**Files:**
- Modify: `services/digest_analysis.py`
- Test: `tests/test_digest_analysis.py`

Note: `title_features` returns bare feature names (`emoji`, `question`, `length_short`). `PatternScore.pattern` for `kind == "title"` holds the same bare name. Compare on that, not on a prefixed string.

**Correction applied during execution.** The implementation below was wrong in
two ways and was fixed in a follow-up commit; a future reader should take the
corrected behaviour as the specification.

- Every title carries exactly one of `length_short` / `length_medium` /
  `length_long`, so a length pattern reaches the loop routinely and produced
  "Your titles never use 'length_short'" — advice nobody can act on, because
  length is not a feature a title can add. `services/weekly_digest.py` already
  special-cased length in `_proposals`; this must too, via a `_LENGTH_PHRASES`
  map keyed on the bare name.
- With `our_titles` empty, every ranked pattern became a finding, telling a
  reader they never use six features when they have published nothing. Guard
  with an early `return ()`, matching `duration_finding`'s treatment of a
  missing median.

- [ ] **Step 1: Write the failing test**

Append to `tests/test_digest_analysis.py`:

```python
from services.competitor_intelligence import PatternScore
from services.digest_analysis import title_pattern_findings


def _pattern(name: str, multiplier: float, samples: int = 6) -> PatternScore:
    return PatternScore(
        kind="title",
        pattern=name,
        samples=samples,
        channels=2,
        median_outperformance=multiplier,
    )


def test_it_names_the_winning_title_features_our_titles_lack() -> None:
    patterns = [_pattern("question", 2.4), _pattern("emoji", 1.8)]

    findings = title_pattern_findings(
        patterns,
        our_titles=["Alcaraz breaks serve 6-5 \U0001f92f"],
    )

    assert len(findings) == 1
    assert "question" in findings[0].headline
    assert "2.40x" in findings[0].evidence
    assert findings[0].samples == 6


def test_a_feature_our_titles_already_use_is_not_advice() -> None:
    findings = title_pattern_findings(
        [_pattern("question", 2.4)],
        our_titles=["Was this the best point ever?"],
    )

    assert findings == ()


def test_hashtag_patterns_are_not_treated_as_title_coverage() -> None:
    """We do not store our own hashtags, so we cannot claim to know them."""

    hashtag = PatternScore(
        kind="hashtag",
        pattern="tennis",
        samples=9,
        channels=3,
        median_outperformance=3.0,
    )

    assert title_pattern_findings([hashtag], our_titles=["a title"]) == ()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_digest_analysis.py -q`
Expected: FAIL, `ImportError: cannot import name 'title_pattern_findings'`

- [ ] **Step 3: Write minimal implementation**

Add the import at the top of `services/digest_analysis.py`:

```python
from services.competitor_intelligence import (
    MIN_CHANNEL_VIDEOS,
    CompetitorVideo,
    PatternScore,
    title_features,
)
```

Append:

```python
def title_pattern_findings(
    patterns: Sequence[PatternScore],
    *,
    our_titles: Sequence[str],
) -> tuple[Finding, ...]:
    """Name ranked title features our own titles do not use.

    Only `kind == "title"` is considered. Hashtag patterns are reported to the
    reader elsewhere as recommendations, because neither the publish ledger nor
    the performance store keeps the hashtags we actually posted - so a coverage
    claim about them would be invented rather than measured.
    """

    ours: set[str] = set()
    for title in our_titles:
        ours.update(title_features(title))

    findings: list[Finding] = []
    for pattern in patterns:
        if pattern.kind != "title" or pattern.pattern in ours:
            continue
        findings.append(
            Finding(
                lever="titles",
                headline=f"Your titles never use '{pattern.pattern}'",
                evidence=(
                    f"titles with '{pattern.pattern}' run "
                    f"{pattern.median_outperformance:.2f}x their own channel "
                    f"median across {pattern.samples} videos in "
                    f"{pattern.channels} channels"
                ),
                action=f"Write the next title with '{pattern.pattern}'",
                samples=pattern.samples,
            )
        )
    return tuple(findings)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_digest_analysis.py -q`
Expected: PASS, 9 passed

- [ ] **Step 5: Commit**

```bash
git add services/digest_analysis.py tests/test_digest_analysis.py
git commit -m "Say which winning title features our own titles never use"
```

---

### Task 4: R3 hook and R4 source rules

Both read our snapshots and both emit thin findings rather than omitting, so they share a task.

**Files:**
- Modify: `services/digest_analysis.py`
- Test: `tests/test_digest_analysis.py`

- [ ] **Step 1: Write the failing test**

Append to `tests/test_digest_analysis.py`:

```python
from datetime import datetime, timezone

from models import Platform
from services.digest_analysis import hook_findings, source_findings
from services.youtube_performance import YouTubePerformanceSnapshot


def _snapshot(
    video_id: str,
    retention: float | None,
    *,
    hook: str | None = "a hook",
    account: str = "example_creator_b",
    views: int = 1000,
) -> YouTubePerformanceSnapshot:
    moment = datetime(2026, 8, 10, tzinfo=timezone.utc)
    return YouTubePerformanceSnapshot(
        video_id=video_id,
        thread_id=f"thread-{video_id}",
        source_platform=Platform.TIKTOK,
        source_key=f"tiktok:{video_id}",
        origin_account=account,
        hook_text=hook,
        metadata_title=f"title {video_id}",
        duration_seconds=30.0,
        window_hours=24,
        published_at=moment,
        fetched_at=moment,
        views=views,
        average_view_percentage=retention,
    )


def test_a_hook_below_our_median_retention_is_raised_for_review() -> None:
    snapshots = [
        _snapshot("a", 80.0),
        _snapshot("b", 60.0),
        _snapshot("c", 30.0, hook="Bro forgot he was in a real match"),
    ]

    findings = hook_findings(snapshots)

    assert len(findings) == 1
    assert "Bro forgot" in findings[0].evidence
    # Association, never causation: no per-second retention curve exists.
    assert "caused" not in findings[0].headline.lower()


def test_hook_findings_are_marked_thin_below_the_confidence_floor() -> None:
    snapshots = [_snapshot("a", 80.0), _snapshot("b", 20.0)]

    findings = hook_findings(snapshots)

    assert findings and all(finding.thin for finding in findings)


def test_source_accounts_are_ranked_by_median_retention() -> None:
    snapshots = [
        _snapshot("a", 80.0, account="good"),
        _snapshot("b", 78.0, account="good"),
        _snapshot("c", 20.0, account="weak"),
        _snapshot("d", 22.0, account="weak"),
    ]

    findings = source_findings(snapshots)

    assert len(findings) == 1
    assert "good" in findings[0].action
    assert "weak" in findings[0].evidence


def test_an_account_with_one_post_is_not_ranked() -> None:
    snapshots = [_snapshot("a", 80.0, account="only"), _snapshot("b", 20.0, account="other")]

    assert source_findings(snapshots) == ()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_digest_analysis.py -q`
Expected: FAIL, `ImportError: cannot import name 'hook_findings'`

- [ ] **Step 3: Write minimal implementation**

Add to the imports in `services/digest_analysis.py`:

```python
from services.weekly_digest import MIN_OWNED_POSTS_FOR_CONFIDENCE
```

If that import is circular once Task 8 edits `weekly_digest.py`, move the constant into `digest_analysis.py` and have `weekly_digest.py` import it from here instead. Check with:
`~/AlcarazAttackPipeline/.venv/bin/python -c "import services.weekly_digest"`

Append:

```python
def hook_findings(
    snapshots: Sequence["YouTubePerformanceSnapshot"],
) -> tuple[Finding, ...]:
    """Raise hooks on posts that retained below our own median.

    Association only. The store holds `average_view_percentage` for the whole
    video and no per-second curve, so nothing here can show that the hook is
    where a viewer left.
    """

    measured = [
        snapshot
        for snapshot in snapshots
        if snapshot.average_view_percentage is not None and snapshot.hook_text
    ]
    if not measured:
        return ()
    median = statistics.median(
        snapshot.average_view_percentage for snapshot in measured
    )
    thin = len(snapshots) < MIN_OWNED_POSTS_FOR_CONFIDENCE
    findings = [
        Finding(
            lever="hook",
            headline="This hook sits with below-median retention",
            evidence=(
                f'"{snapshot.hook_text}" held '
                f"{snapshot.average_view_percentage:.0f}% against your median "
                f"{median:.0f}%"
            ),
            action="Try a sharper opening line on the next edit from this angle",
            samples=len(measured),
            thin=thin,
        )
        for snapshot in measured
        if snapshot.average_view_percentage < median
    ]
    return tuple(findings)


def source_findings(
    snapshots: Sequence["YouTubePerformanceSnapshot"],
) -> tuple[Finding, ...]:
    """Rank origin accounts by the median retention of what they produced."""

    by_account: dict[str, list[float]] = defaultdict(list)
    for snapshot in snapshots:
        if snapshot.origin_account and snapshot.average_view_percentage is not None:
            by_account[snapshot.origin_account].append(
                snapshot.average_view_percentage
            )

    ranked = {
        account: statistics.median(values)
        for account, values in by_account.items()
        if len(values) >= MIN_ACCOUNT_POSTS
    }
    if len(ranked) < 2:
        return ()

    best = max(ranked, key=lambda account: ranked[account])
    worst = min(ranked, key=lambda account: ranked[account])
    total = sum(len(by_account[account]) for account in ranked)
    return (
        Finding(
            lever="sources",
            headline=f"Sources from {best} retain best",
            evidence=(
                f"{best} median {ranked[best]:.0f}% over "
                f"{len(by_account[best])} posts; {worst} median "
                f"{ranked[worst]:.0f}% over {len(by_account[worst])} posts"
            ),
            action=f"Favour {best} in the scout's account list",
            samples=total,
            thin=len(snapshots) < MIN_OWNED_POSTS_FOR_CONFIDENCE,
        ),
    )
```

Add the typing import at the top so the annotations resolve:

```python
from services.youtube_performance import YouTubePerformanceSnapshot
```

- [ ] **Step 4: Run test to verify it passes**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_digest_analysis.py -q`
Expected: PASS, 13 passed

- [ ] **Step 5: Commit**

```bash
git add services/digest_analysis.py tests/test_digest_analysis.py
git commit -m "Review hooks and source accounts against our own retention"
```

---

### Task 5: R5 recency-cohort trends

`published_on` is a `YYYYMMDD` string, so parsing is explicit and malformed values are skipped rather than crashing the digest.

**Files:**
- Modify: `services/digest_analysis.py`
- Test: `tests/test_digest_analysis.py`

- [ ] **Step 1: Write the failing test**

Append to `tests/test_digest_analysis.py`:

```python
from services.digest_analysis import trend_findings


NOW = datetime(2026, 8, 18, tzinfo=timezone.utc)


QUESTION = "Best point ever?"      # title_features -> question, length_short
PLAIN = "A plain rally clip here"  # title_features -> length_medium


def _cohort_videos() -> list[CompetitorVideo]:
    """'question' wins recently and lost before, with both cohorts judgeable.

    Each cohort needs at least MIN_CHANNEL_VIDEOS (5) videos in the channel or
    rank_patterns drops it, and 'question' must sit on at most
    MAX_CHANNEL_PATTERN_COVERAGE (0.8) of each cohort or it is treated as that
    channel's boilerplate. Four of eight satisfies both.
    """

    videos: list[CompetitorVideo] = []
    for index in range(4):
        # Recent: median of the eight is 200, so question runs 1.50x.
        videos.append(_video(f"newq{index}", "c1", 300, title=QUESTION, published_on="20260815"))
        videos.append(_video(f"newp{index}", "c1", 100, title=PLAIN, published_on="20260815"))
        # Older: median of the eight is 125, so question runs 0.40x.
        videos.append(_video(f"oldq{index}", "c1", 50, title=QUESTION, published_on="20260501"))
        videos.append(_video(f"oldp{index}", "c1", 200, title=PLAIN, published_on="20260501"))
    return videos


def test_a_pattern_stronger_in_recent_uploads_is_reported_as_rising() -> None:
    rising, fading = trend_findings(_cohort_videos(), now=NOW)

    assert any("question" in finding.headline for finding in rising)
    # Recency, never velocity: no view history exists to claim growth from.
    assert all("growing" not in finding.evidence for finding in rising)
    assert all("faster" not in finding.evidence for finding in rising)


def test_a_pattern_present_in_only_one_cohort_earns_no_verdict() -> None:
    """One cohort shows a level, not a direction."""

    videos = [
        _video(f"newq{i}", "c1", 300, title=QUESTION, published_on="20260815")
        for i in range(4)
    ]
    videos.extend(
        _video(f"newp{i}", "c1", 100, title=PLAIN, published_on="20260815")
        for i in range(4)
    )
    # The older cohort is large enough to rank, but carries no question titles.
    videos.extend(
        _video(f"oldp{i}", "c1", 150, title=PLAIN, published_on="20260501")
        for i in range(8)
    )

    rising, fading = trend_findings(videos, now=NOW)

    assert not any("question" in finding.headline for finding in rising + fading)


def test_an_unparseable_publish_date_is_skipped_not_fatal() -> None:
    videos = _cohort_videos()
    videos.append(_video("broken", "c1", 100, published_on="not-a-date"))
    videos.append(_video("missing", "c1", 100, published_on=None))

    rising, fading = trend_findings(videos, now=NOW)

    assert isinstance(rising, tuple)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_digest_analysis.py -q`
Expected: FAIL, `ImportError: cannot import name 'trend_findings'`

- [ ] **Step 3: Write minimal implementation**

Add to imports in `services/digest_analysis.py`:

```python
from datetime import datetime, timedelta

from services.competitor_intelligence import (
    MIN_CHANNEL_VIDEOS,
    MIN_PATTERN_SAMPLES,
    CompetitorVideo,
    PatternScore,
    rank_patterns,
    title_features,
)
```

Append:

```python
def _published_date(video: CompetitorVideo) -> datetime | None:
    """Parse the store's YYYYMMDD string, skipping anything unreadable.

    A malformed date is one bad row from a third-party scrape, and losing the
    whole weekly digest to it would be a poor trade.
    """

    raw = (video.published_on or "").strip()
    if len(raw) != 8 or not raw.isdigit():
        return None
    try:
        return datetime.strptime(raw, "%Y%m%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def trend_findings(
    videos: Sequence[CompetitorVideo],
    *,
    now: datetime,
) -> tuple[tuple[Finding, ...], tuple[Finding, ...]]:
    """Compare pattern strength in recent uploads against older ones.

    Recency cohorts, not velocity. The store keeps one row per video and
    overwrites `view_count` each capture, so no view history exists to measure
    growth from. A verdict needs MIN_PATTERN_SAMPLES videos in *both* cohorts,
    because a direction cannot be read off a single side.
    """

    cutoff = now - timedelta(days=TREND_RECENT_DAYS)
    recent: list[CompetitorVideo] = []
    older: list[CompetitorVideo] = []
    for video in videos:
        published = _published_date(video)
        if published is None:
            continue
        (recent if published >= cutoff else older).append(video)

    recent_scores = {
        (score.kind, score.pattern): score for score in rank_patterns(recent, limit=50)
    }
    older_scores = {
        (score.kind, score.pattern): score for score in rank_patterns(older, limit=50)
    }

    rising: list[Finding] = []
    fading: list[Finding] = []
    for key, new_score in recent_scores.items():
        old_score = older_scores.get(key)
        if old_score is None:
            continue
        if new_score.samples < MIN_PATTERN_SAMPLES or old_score.samples < MIN_PATTERN_SAMPLES:
            continue
        direction = rising if new_score.median_outperformance > old_score.median_outperformance else fading
        verb = "gaining" if direction is rising else "losing"
        direction.append(
            Finding(
                lever="trend",
                headline=f"'{key[1]}' is {verb} ground in recent uploads",
                evidence=(
                    f"{new_score.median_outperformance:.2f}x across "
                    f"{new_score.samples} uploads in the last "
                    f"{TREND_RECENT_DAYS} days, against "
                    f"{old_score.median_outperformance:.2f}x across "
                    f"{old_score.samples} older ones"
                ),
                action=(
                    f"Lean into '{key[1]}'" if direction is rising
                    else f"Stop relying on '{key[1]}'"
                ),
                samples=new_score.samples + old_score.samples,
            )
        )
    return tuple(rising), tuple(fading)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_digest_analysis.py -q`
Expected: PASS, 16 passed

- [ ] **Step 5: Commit**

```bash
git add services/digest_analysis.py tests/test_digest_analysis.py
git commit -m "Compare recent uploads against older ones, and call it that"
```

---

### Task 6: DeepReport composition

**Files:**
- Create: `services/digest_report.py`
- Test: `tests/test_digest_report.py`

- [ ] **Step 1: Write the failing test**

```python
"""Composing the deep weekly report from the stores."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from config import Settings
from models import Platform
from services.digest_report import build_deep_report
from services.youtube_performance import YouTubePerformanceStore

NOW = datetime(2026, 8, 18, 9, 0, tzinfo=timezone.utc)


def _settings(tmp_path) -> Settings:
    return Settings(
        mock_mode=True,
        competitor_intelligence_ledger_path=tmp_path / "competitor.sqlite",
        youtube_performance_ledger_path=tmp_path / "performance.sqlite",
        publish_ledger_path=tmp_path / "publish_ledger.sqlite",
        telegram_review_registry_path=tmp_path / "reviews.sqlite",
        _env_file=None,
    )


def test_an_empty_deployment_reports_its_limits_instead_of_advice(tmp_path) -> None:
    """Saying there is not enough data is a real answer; inventing a tip is not."""

    report = build_deep_report(_settings(tmp_path), now=NOW)

    assert report.actions == ()
    assert report.videos == ()
    assert any("not enough" in limit.lower() for limit in report.limits)


def test_only_posts_inside_the_period_are_reviewed(tmp_path) -> None:
    """Medians use the whole baseline; the review list stays bounded."""

    settings = _settings(tmp_path)
    store = YouTubePerformanceStore(settings=settings)
    for index, age_days in enumerate((1, 3, 40)):
        published = NOW - timedelta(days=age_days)
        store.record(
            video_id=f"vid{index}",
            thread_id=f"thread-{index}",
            source_platform=Platform.TIKTOK,
            source_key=f"tiktok:{index}",
            window_hours=24,
            published_at=published,
            fetched_at=published + timedelta(hours=24),
            views=1000,
            average_view_percentage=50.0,
            metadata_title=f"Title {index}",
        )

    report = build_deep_report(settings, now=NOW)

    assert {video.video_id for video in report.videos} == {"vid0", "vid1"}
    assert report.baseline_posts == 3
```

Before writing the implementation, confirm the recording API:
`~/AlcarazAttackPipeline/.venv/bin/python -c "import inspect, services.youtube_performance as m; print(inspect.signature(m.YouTubePerformanceStore.record))"`
If the method is named differently, adjust the test to the real API before Step 2.

- [ ] **Step 2: Run test to verify it fails**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_digest_report.py -q`
Expected: FAIL, `ModuleNotFoundError: No module named 'services.digest_report'`

- [ ] **Step 3: Write minimal implementation**

```python
"""Assemble the deep weekly report from the ledgers, without a network."""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Sequence

from config import Settings, get_settings
from services.competitor_intelligence import (
    ChannelProfile,
    CompetitorIntelligenceStore,
    PatternScore,
    build_profile,
    rank_patterns,
)
from services.digest_analysis import (
    MAX_SUMMARY_ACTIONS,
    MAX_TIPS_PER_VIDEO,
    Finding,
    duration_finding,
    hook_findings,
    source_findings,
    title_pattern_findings,
    trend_findings,
)
from services.weekly_digest import DIGEST_PERIOD_DAYS, MAX_REPORTED_PATTERNS
from services.youtube_performance import (
    YouTubePerformanceSnapshot,
    YouTubePerformanceStore,
)


@dataclass(frozen=True, slots=True)
class VideoReview:
    """One of our posts, measured against our own baseline."""

    video_id: str
    title: str
    views: int
    retention: float | None
    retention_delta: float | None
    duration_seconds: float | None
    hook_text: str | None
    origin_account: str | None
    tips: tuple[Finding, ...] = field(default=())


@dataclass(frozen=True, slots=True)
class DeepReport:
    """Everything the weekly report shows, already measured."""

    period_start: date
    period_end: date
    generated_at: datetime
    baseline_posts: int
    actions: tuple[Finding, ...] = field(default=())
    videos: tuple[VideoReview, ...] = field(default=())
    channels: tuple[ChannelProfile, ...] = field(default=())
    patterns: tuple[PatternScore, ...] = field(default=())
    rising: tuple[Finding, ...] = field(default=())
    fading: tuple[Finding, ...] = field(default=())
    limits: tuple[str, ...] = field(default=())


def build_deep_report(
    settings: Settings | None = None,
    *,
    now: datetime | None = None,
    performance_store: YouTubePerformanceStore | None = None,
    competitor_store: CompetitorIntelligenceStore | None = None,
) -> DeepReport:
    settings = settings or get_settings()
    instant = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    performance = performance_store or YouTubePerformanceStore(settings=settings)
    competitors = competitor_store or CompetitorIntelligenceStore(settings=settings)

    snapshots = performance.snapshots(window_hours=24)
    videos = competitors.videos()
    period_start = (instant - timedelta(days=DIGEST_PERIOD_DAYS)).date()
    period_end = instant.date()

    retentions = [
        snapshot.average_view_percentage
        for snapshot in snapshots
        if snapshot.average_view_percentage is not None
    ]
    median_retention = statistics.median(retentions) if retentions else None
    durations = [
        snapshot.duration_seconds
        for snapshot in snapshots
        if snapshot.duration_seconds is not None
    ]
    median_duration = statistics.median(durations) if durations else None

    patterns = rank_patterns(videos, limit=MAX_REPORTED_PATTERNS)
    our_titles = [
        snapshot.metadata_title for snapshot in snapshots if snapshot.metadata_title
    ]
    title_tips = title_pattern_findings(patterns, our_titles=our_titles)
    length_tip = duration_finding(videos, our_median_duration=median_duration)
    hooks = hook_findings(snapshots)
    sources = source_findings(snapshots)
    rising, fading = trend_findings(videos, now=instant)

    reviewed = [
        snapshot
        for snapshot in snapshots
        if snapshot.published_at.astimezone(timezone.utc).date() >= period_start
    ]
    reviews = tuple(
        VideoReview(
            video_id=snapshot.video_id,
            title=snapshot.metadata_title or snapshot.video_id,
            views=snapshot.views,
            retention=snapshot.average_view_percentage,
            retention_delta=(
                snapshot.average_view_percentage - median_retention
                if snapshot.average_view_percentage is not None
                and median_retention is not None
                else None
            ),
            duration_seconds=snapshot.duration_seconds,
            hook_text=snapshot.hook_text,
            origin_account=snapshot.origin_account,
            tips=_tips_for(snapshot, title_tips, length_tip, hooks),
        )
        for snapshot in reviewed
    )

    actions = tuple(
        finding
        for finding in (*title_tips, length_tip, *sources)
        if finding is not None
    )[:MAX_SUMMARY_ACTIONS]

    return DeepReport(
        period_start=period_start,
        period_end=period_end,
        generated_at=instant,
        baseline_posts=len(snapshots),
        actions=actions,
        videos=reviews,
        channels=_channels(competitors, videos),
        patterns=tuple(patterns),
        rising=rising,
        fading=fading,
        limits=_limits(snapshots, videos, actions),
    )


def _tips_for(
    snapshot: YouTubePerformanceSnapshot,
    title_tips: Sequence[Finding],
    length_tip: Finding | None,
    hooks: Sequence[Finding],
) -> tuple[Finding, ...]:
    tips: list[Finding] = []
    for finding in hooks:
        if snapshot.hook_text and f'"{snapshot.hook_text}"' in finding.evidence:
            tips.append(finding)
    if length_tip is not None:
        tips.append(length_tip)
    tips.extend(title_tips)
    return tuple(tips[:MAX_TIPS_PER_VIDEO])


def _channels(
    store: CompetitorIntelligenceStore,
    videos: Sequence,
) -> tuple[ChannelProfile, ...]:
    by_channel: dict[str, list] = {}
    for video in videos:
        by_channel.setdefault(video.channel_title or video.channel_id, []).append(video)
    profiles = [
        profile
        for handle, channel_videos in by_channel.items()
        if (profile := build_profile(handle, channel_videos)) is not None
    ]
    profiles.sort(key=lambda profile: -profile.median_views)
    return tuple(profiles)


def _limits(
    snapshots: Sequence[YouTubePerformanceSnapshot],
    videos: Sequence,
    actions: Sequence[Finding],
) -> tuple[str, ...]:
    """State what this week's data cannot support, rather than staying silent."""

    limits = [
        "Trends compare recent uploads against older ones. The store keeps no "
        "view history, so none of this measures growth over time.",
        "Hashtag patterns are niche recommendations only: we do not store the "
        "hashtags our own posts used, so no coverage claim is possible.",
        "Retention is an average over the whole video. There is no per-second "
        "curve, so no finding here shows where a viewer left.",
    ]
    if not snapshots:
        limits.append("No measured posts yet, so there is not enough data to advise.")
    if not videos:
        limits.append("No competitor captures yet, so there is not enough data to compare against.")
    if not actions:
        limits.append("Nothing cleared the evidence bar this week.")
    return tuple(limits)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_digest_report.py -q`
Expected: PASS, 2 passed

- [ ] **Step 5: Commit**

```bash
git add services/digest_report.py tests/test_digest_report.py
git commit -m "Compose the deep report, and say plainly when it has nothing"
```

---

### Task 7: HTML rendering

**Files:**
- Create: `services/digest_html.py`
- Test: `tests/test_digest_html.py`

- [ ] **Step 1: Write the failing test**

```python
"""The attached report is one self-contained, escaped document."""

from __future__ import annotations

from datetime import date, datetime, timezone

from services.competitor_intelligence import PatternScore
from services.digest_analysis import Finding
from services.digest_html import render_html
from services.digest_report import DeepReport, VideoReview

NOW = datetime(2026, 8, 18, 9, 0, tzinfo=timezone.utc)


def _report(**overrides) -> DeepReport:
    base = dict(
        period_start=date(2026, 8, 11),
        period_end=date(2026, 8, 18),
        generated_at=NOW,
        baseline_posts=5,
        limits=("Trends compare recent uploads against older ones.",),
    )
    base.update(overrides)
    return DeepReport(**base)


def test_the_report_makes_no_external_request() -> None:
    """It has to open offline, and must not phone anywhere when it does."""

    html = render_html(_report())

    assert "http://" not in html
    assert "https://" not in html
    assert "<script" not in html.lower()


def test_competitor_text_is_escaped_not_trusted() -> None:
    """Titles are third-party scrape output going into a document you open."""

    hostile = PatternScore(
        kind="title",
        pattern="<script>alert(1)</script>",
        samples=5,
        channels=2,
        median_outperformance=2.0,
    )

    html = render_html(_report(patterns=(hostile,)))

    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;" in html


def test_a_thin_finding_is_marked_as_such() -> None:
    thin = Finding(
        lever="hook",
        headline="This hook sits with below-median retention",
        evidence="held 30% against your median 60%",
        action="Try a sharper opening",
        samples=2,
        thin=True,
    )

    html = render_html(_report(actions=(thin,)))

    assert "thin evidence" in html.lower()


def test_every_video_review_reaches_the_document() -> None:
    review = VideoReview(
        video_id="vid1",
        title="Alcaraz breaks serve",
        views=6056,
        retention=76.0,
        retention_delta=15.0,
        duration_seconds=30.0,
        hook_text="Alcaraz breaks serve",
        origin_account="example_creator_c",
    )

    html = render_html(_report(videos=(review,)))

    assert "Alcaraz breaks serve" in html
    assert "6,056" in html
```

- [ ] **Step 2: Run test to verify it fails**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_digest_html.py -q`
Expected: FAIL, `ModuleNotFoundError: No module named 'services.digest_html'`

- [ ] **Step 3: Write minimal implementation**

```python
"""Render the deep report as one self-contained HTML document.

Inline styles and no external references, so the file opens offline and cannot
report that it was opened. Every interpolated value is escaped: competitor
titles are third-party scrape output, and this document gets opened by hand.
"""

from __future__ import annotations

from html import escape
from typing import Sequence

from services.digest_analysis import Finding
from services.digest_report import DeepReport, VideoReview


_STYLE = """
:root { color-scheme: light dark; }
body { font: 16px/1.5 -apple-system, system-ui, sans-serif; margin: 2rem auto;
       max-width: 46rem; padding: 0 1rem; }
h1 { font-size: 1.5rem; margin-bottom: 0.25rem; }
h2 { font-size: 1.1rem; margin-top: 2rem; border-bottom: 1px solid #8884;
     padding-bottom: 0.25rem; }
.meta { opacity: 0.7; font-size: 0.9rem; }
.finding { margin: 0.75rem 0; padding-left: 0.75rem; border-left: 3px solid #8886; }
.evidence { opacity: 0.8; font-size: 0.92rem; }
.action { font-weight: 600; }
.thin { font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.04em;
        opacity: 0.7; }
.video { margin: 1rem 0; padding: 0.75rem; border: 1px solid #8884;
         border-radius: 6px; }
.numbers { font-variant-numeric: tabular-nums; opacity: 0.85;
           font-size: 0.92rem; }
.limits li { opacity: 0.8; font-size: 0.92rem; }
"""


def render_html(report: DeepReport) -> str:
    parts = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>Weekly digest {report.period_start} to {report.period_end}</title>",
        f"<style>{_STYLE}</style></head><body>",
        f"<h1>Weekly digest</h1>",
        f'<p class="meta">{report.period_start} to {report.period_end} · '
        f"generated {report.generated_at:%Y-%m-%d %H:%M} UTC · "
        f"baseline {report.baseline_posts} measured posts</p>",
    ]

    parts.append("<h2>Do this week</h2>")
    parts.append(
        _findings_html(report.actions)
        if report.actions
        else "<p>Nothing cleared the evidence bar this week.</p>"
    )

    parts.append("<h2>Your posts</h2>")
    if report.videos:
        parts.extend(_video_html(video) for video in report.videos)
    else:
        parts.append("<p>No posts published in this period.</p>")

    parts.append("<h2>Competitors</h2>")
    if report.patterns:
        parts.append("<ul>")
        parts.extend(
            f"<li>{escape(pattern.kind)}:{escape(pattern.pattern)} — "
            f"{pattern.median_outperformance:.2f}x over {pattern.samples} videos "
            f"in {pattern.channels} channels</li>"
            for pattern in report.patterns
        )
        parts.append("</ul>")
    else:
        parts.append("<p>No competitor patterns cleared the sample minimum.</p>")

    parts.append("<h2>Trends</h2>")
    if report.rising or report.fading:
        parts.append(_findings_html(tuple(report.rising) + tuple(report.fading)))
    else:
        parts.append(
            "<p>No pattern had enough uploads in both the recent and the older "
            "cohort to show a direction.</p>"
        )

    parts.append("<h2>Method and limits</h2><ul class='limits'>")
    parts.extend(f"<li>{escape(limit)}</li>" for limit in report.limits)
    parts.append("</ul></body></html>")
    return "\n".join(parts)


def _findings_html(findings: Sequence[Finding]) -> str:
    return "\n".join(
        "<div class='finding'>"
        f"<div class='action'>{escape(finding.headline)}</div>"
        f"<div class='evidence'>{escape(finding.evidence)}</div>"
        f"<div>{escape(finding.action)}</div>"
        + (
            f"<div class='thin'>thin evidence — {finding.samples} observations</div>"
            if finding.thin
            else ""
        )
        + "</div>"
        for finding in findings
    )


def _video_html(video: VideoReview) -> str:
    retention = (
        f"{video.retention:.0f}%" if video.retention is not None else "no retention"
    )
    delta = (
        f" ({video.retention_delta:+.0f} pts vs your median)"
        if video.retention_delta is not None
        else ""
    )
    duration = (
        f" · {video.duration_seconds:.0f}s" if video.duration_seconds is not None else ""
    )
    account = f" · from {escape(video.origin_account)}" if video.origin_account else ""
    return (
        "<div class='video'>"
        f"<div><strong>{escape(video.title)}</strong></div>"
        f"<div class='numbers'>{video.views:,} views · {retention}{delta}"
        f"{duration}{account}</div>"
        + (_findings_html(video.tips) if video.tips else "")
        + "</div>"
    )
```

- [ ] **Step 4: Run test to verify it passes**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_digest_html.py -q`
Expected: PASS, 4 passed

- [ ] **Step 5: Commit**

```bash
git add services/digest_html.py tests/test_digest_html.py
git commit -m "Render the report as one offline, escaped document"
```

---

### Task 8: Telegram send_document

**Files:**
- Modify: `services/telegram.py`
- Test: `tests/test_telegram_send_document.py`

- [ ] **Step 1: Write the failing test**

```python
"""Sending the weekly report as a Telegram document."""

from __future__ import annotations

import pytest

from config import Settings
from services.telegram import send_document


@pytest.mark.asyncio
async def test_mock_mode_never_touches_the_network(tmp_path) -> None:
    """Hermetic runs must not post, exactly as send_operational_alert does not."""

    report = tmp_path / "report.html"
    report.write_text("<html></html>", encoding="utf-8")

    await send_document(
        report,
        caption="Weekly digest",
        settings=Settings(mock_mode=True, _env_file=None),
    )


@pytest.mark.asyncio
async def test_a_missing_file_is_refused_before_any_request(tmp_path) -> None:
    with pytest.raises(FileNotFoundError):
        await send_document(
            tmp_path / "absent.html",
            caption="Weekly digest",
            settings=Settings(mock_mode=True, _env_file=None),
        )
```

- [ ] **Step 2: Run test to verify it fails**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_telegram_send_document.py -q`
Expected: FAIL, `ImportError: cannot import name 'send_document'`

- [ ] **Step 3: Write minimal implementation**

Append to `services/telegram.py`, beside `send_operational_alert`:

```python
async def send_document(
    path: Path,
    *,
    caption: str,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> None:
    """Upload a file to the configured chat as a Telegram document.

    The caption is escaped like every other caller's prose. The file is read
    before mock mode short-circuits, so a missing path fails the same way in
    tests as in production rather than only in production.
    """

    resolved = path.expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(f"no document to send at {resolved}")

    settings = settings or get_settings()
    if settings.use_mock_telegram:
        return
    bot_token = secret_value(settings.telegram_bot_token)
    chat_id = secret_value(settings.telegram_chat_id)
    if bot_token is None or chat_id is None:
        raise ValueError("sending a document requires TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")

    base_url = str(settings.telegram_api_base_url).rstrip("/")
    url = f"{base_url}/bot{bot_token}/sendDocument"
    owns_client = client is None
    client = client or httpx.AsyncClient(timeout=settings.request_timeout_seconds)
    try:
        with resolved.open("rb") as handle:
            response = await client.post(
                url,
                data={
                    "chat_id": chat_id,
                    "caption": escape_html(caption)[:1024],
                    "parse_mode": "HTML",
                },
                files={"document": (resolved.name, handle, "text/html")},
            )
        _raise_for_telegram_status(response)
    finally:
        if owns_client:
            await client.aclose()
```

Confirm `Path` is already imported at the top of `services/telegram.py`; add `from pathlib import Path` if not.

- [ ] **Step 4: Run test to verify it passes**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_telegram_send_document.py -q`
Expected: PASS, 2 passed

- [ ] **Step 5: Commit**

```bash
git add services/telegram.py tests/test_telegram_send_document.py
git commit -m "Let the operator be sent a file, not only a message"
```

---

### Task 9: Summary gains actions and keeps its per-video lines

**Files:**
- Modify: `services/weekly_digest.py`
- Test: `tests/test_weekly_digest.py`

- [ ] **Step 1: Write the failing test**

Append to `tests/test_weekly_digest.py`:

```python
from services.digest_analysis import Finding
from services.weekly_digest import MAX_SUMMARY_VIDEOS, _actions_section


def test_do_this_week_outranks_every_other_section() -> None:
    """It is the only section that says what to change, so it is dropped last."""

    section = _actions_section(
        (
            Finding(
                lever="titles",
                headline="Your titles never use 'question'",
                evidence="2.40x across 6 videos",
                action="Write the next title with 'question'",
                samples=6,
            ),
        )
    )

    assert section.title == "Do this week"
    assert section.priority > 100
    assert "question" in section.lines[0]


def test_the_summary_keeps_its_per_video_lines(tmp_path: Path) -> None:
    """A file you have not opened is not a digest; the message stands alone."""

    settings = _settings(tmp_path)
    store = YouTubePerformanceStore(settings=settings)
    for index in range(MAX_SUMMARY_VIDEOS + 2):
        moment = NOW - timedelta(days=index + 1)
        store.record(
            video_id=f"vid{index}",
            thread_id=f"thread-{index}",
            source_platform=Platform.TIKTOK,
            source_key=f"tiktok:{index}",
            window_hours=24,
            published_at=moment,
            fetched_at=moment + timedelta(hours=24),
            views=1000 + index,
            average_view_percentage=50.0,
            metadata_title=f"Title {index}",
        )

    message = build_digest(settings, now=NOW).as_message()

    assert "Title 0" in message
    assert message.count("views") >= MAX_SUMMARY_VIDEOS
    assert "2 more in the attached report" in message


def test_the_message_names_the_attachment_it_comes_with() -> None:
    """The reader has to know a report exists before they will look for it."""

    message = build_digest(_settings(tmp_path), now=NOW).as_message()

    assert "full report attached" in message.lower()


def test_do_this_week_survives_a_message_that_will_not_fit() -> None:
    """Under budget pressure the section that says what to change is kept.

    Sections are dropped lowest-priority-first, so this is the one ordering
    guarantee worth asserting: a digest trimmed down to numbers with no advice
    is the failure this whole feature exists to prevent.
    """

    actions = _actions_section(
        (
            Finding(
                lever="titles",
                headline="Your titles never use 'question'",
                evidence="2.40x across 6 videos",
                action="Write the next title with 'question'",
                samples=6,
            ),
        )
    )
    filler = DigestSection(
        title="Filler",
        lines=tuple("x" * 200 for _ in range(30)),
        priority=10,
    )
    report = DigestReport(generated_at=NOW, sections=(filler, actions))

    message = report.as_message()

    assert len(message) <= TELEGRAM_MESSAGE_LIMIT
    assert "Do this week" in message
```

The test module needs these imports at the top if they are not already there:

```python
from datetime import timedelta

from models import Platform
from services.digest_analysis import Finding
from services.telegram import TELEGRAM_MESSAGE_LIMIT
from services.weekly_digest import (
    MAX_SUMMARY_VIDEOS,
    DigestReport,
    DigestSection,
    _actions_section,
    build_digest,
)
from services.youtube_performance import YouTubePerformanceStore
```

Adjust the `store.record(...)` call to the real API confirmed in Task 6. The
`test_the_message_names_the_attachment_it_comes_with` test needs the `tmp_path`
fixture in its signature; add it.

- [ ] **Step 2: Run test to verify it fails**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_weekly_digest.py -q`
Expected: FAIL, `ImportError: cannot import name 'MAX_SUMMARY_VIDEOS'`

- [ ] **Step 3: Write minimal implementation**

In `services/weekly_digest.py`, add beside the other constants:

```python
#: Per-video lines the message carries. The rest are counted and named, because
#: a message that silently drops posts reads the same as one with fewer posts.
MAX_SUMMARY_VIDEOS = 5
```

Replace the `[:5]` in `_owned_section` with `[:MAX_SUMMARY_VIDEOS]`, and after
the per-video loop add:

```python
    remainder = len(snapshots) - MAX_SUMMARY_VIDEOS
    if remainder > 0:
        lines.append(f"+{remainder} more in the attached report")
```

Add the actions section:

```python
def _actions_section(actions: Sequence[Finding]) -> DigestSection:
    """The only section that says what to change, so nothing outranks it."""

    lines = [
        f"{finding.action} — {finding.evidence}"
        + (" [thin evidence]" if finding.thin else "")
        for finding in actions
    ]
    return DigestSection(
        title="Do this week",
        lines=tuple(lines) or ("nothing cleared the evidence bar this week",),
        priority=110,
    )
```

Import `Finding` from `services.digest_analysis` and `build_deep_report` from
`services.digest_report`, then add `_actions_section(report.actions)` to the
`sections` list in `build_digest`, building the deep report once and reusing it.

Add the closing line naming the attachment. In `DigestReport.as_message`, after
the sections are assembled, append a final block:

```python
        blocks.append("Full report attached.")
```

so the reader knows the document exists. It is a fixed line rather than a
section because a pointer that gets dropped under budget pressure points at
nothing.

If importing `digest_report` into `weekly_digest` is circular (Task 6 imports
`DIGEST_PERIOD_DAYS` and `MAX_REPORTED_PATTERNS` from `weekly_digest`), move
those two constants into `services/digest_analysis.py` and import them from
there in both modules. Verify with:
`~/AlcarazAttackPipeline/.venv/bin/python -c "import services.weekly_digest, services.digest_report"`

- [ ] **Step 4: Run test to verify it passes**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_weekly_digest.py -q`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add services/weekly_digest.py tests/test_weekly_digest.py
git commit -m "Lead the digest with what to change, and keep the posts visible"
```

---

### Task 10: Worker writes the report and sends both

**Files:**
- Modify: `digest_worker.py`
- Test: `tests/test_digest_worker.py`

- [ ] **Step 1: Write the failing test**

Append to `tests/test_digest_worker.py` (create it if absent, with the imports below):

```python
"""The worker renders, writes and delivers the weekly digest."""

from __future__ import annotations

from pathlib import Path

import digest_worker


def test_send_writes_the_report_next_to_the_runs_directory(tmp_path, monkeypatch) -> None:
    written: dict[str, Path] = {}

    async def _fake_send_document(path, *, caption, settings=None, client=None):
        written["path"] = Path(path)

    async def _fake_send_alert(message, *, settings=None, client=None):
        written["message"] = message

    monkeypatch.setattr(digest_worker, "send_document", _fake_send_document)
    monkeypatch.setattr(digest_worker, "send_operational_alert", _fake_send_alert)
    monkeypatch.setattr(digest_worker, "REPORT_DIR", tmp_path)

    exit_code = digest_worker.main(["--send", "--lock-path", str(tmp_path / "lock")])

    assert exit_code == 0
    assert written["path"].exists()
    assert written["path"].suffix == ".html"


def test_a_document_failure_does_not_fail_the_digest(tmp_path, monkeypatch) -> None:
    """The summary is already delivered; the attachment is a convenience."""

    async def _boom(path, *, caption, settings=None, client=None):
        raise RuntimeError("telegram is down")

    async def _fake_send_alert(message, *, settings=None, client=None):
        return None

    monkeypatch.setattr(digest_worker, "send_document", _boom)
    monkeypatch.setattr(digest_worker, "send_operational_alert", _fake_send_alert)
    monkeypatch.setattr(digest_worker, "REPORT_DIR", tmp_path)

    assert digest_worker.main(["--send", "--lock-path", str(tmp_path / "lock")]) == 0
```

- [ ] **Step 2: Run test to verify it fails**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_digest_worker.py -q`
Expected: FAIL, `AttributeError: module 'digest_worker' has no attribute 'send_document'`

- [ ] **Step 3: Write minimal implementation**

In `digest_worker.py`, extend the imports and add the report directory:

```python
from services.digest_html import render_html
from services.digest_report import build_deep_report
from services.telegram import send_document, send_operational_alert

REPORT_DIR = Path("runs")
```

Replace the body of `run` after `print(message)` with:

```python
    if not args.send:
        # Printing is the default because a digest is a message to a human, and
        # sending one is not something to do as a side effect of rendering it.
        print("\n(not sent; pass --send to deliver to Telegram)", file=sys.stderr)
        return 0
    await send_operational_alert(message, settings=settings)
    deep = build_deep_report(settings)
    report_path = REPORT_DIR / f"weekly-digest-{deep.period_end:%Y-%m-%d}.html"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(render_html(deep), encoding="utf-8")
    try:
        await send_document(
            report_path,
            caption=f"Full report, {deep.period_start} to {deep.period_end}",
            settings=settings,
        )
    except Exception as exc:  # noqa: BLE001 - the summary already landed
        # The digest is delivered at this point. A transport fault on the
        # attachment is worth reporting, not worth failing the run over.
        print(f"\n(report not attached: {type(exc).__name__})", file=sys.stderr)
    print("\n(sent)", file=sys.stderr)
    return 0
```

- [ ] **Step 4: Run test to verify it passes**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_digest_worker.py -q`
Expected: PASS, 2 passed

- [ ] **Step 5: Commit**

```bash
git add digest_worker.py tests/test_digest_worker.py
git commit -m "Attach the full report to the weekly message"
```

---

### Task 11: Whole-suite verification and a real render

**Files:** none modified unless a failure is found.

- [ ] **Step 1: Extend the no-network guarantee to the deep report**

The existing `test_digest_reads_no_network` covers `build_digest`. The deep
report is a second entry point into the same stores and needs the same
guarantee, since it now runs on every send. Append to `tests/test_weekly_digest.py`:

```python
def test_the_deep_report_reads_no_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Same promise as build_digest: the weekly job reads ledgers, not the wire."""

    def _forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("the weekly report must not open a network client")

    monkeypatch.setattr(httpx, "Client", _forbidden)
    monkeypatch.setattr(httpx, "AsyncClient", _forbidden)

    build_deep_report(_settings(tmp_path), now=NOW)
```

Add `import httpx` and `from services.digest_report import build_deep_report` to
the test module if absent. Match whatever monkeypatching style the existing
`test_digest_reads_no_network` uses rather than inventing a second one.

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/test_weekly_digest.py -q`
Expected: PASS

- [ ] **Step 2: Run the full suite from the worktree**

Run: `~/AlcarazAttackPipeline/.venv/bin/python -m pytest tests/ -q`
Expected: PASS, no failures. If a no-network test fails, the deep report is
opening a client; that is a real defect, not a test to relax.

- [ ] **Step 3: Lint**

Run: `ruff check services/digest_analysis.py services/digest_report.py services/digest_html.py services/weekly_digest.py services/telegram.py digest_worker.py tests/`
Expected: `All checks passed!`

- [ ] **Step 4: Render against the real ledgers without sending**

Run: `cd ~/AlcarazAttackPipeline && .venv/bin/python digest_worker.py`
Expected: the summary prints with a "Do this week" section, per-video lines, and
`(not sent; pass --send to deliver to Telegram)`. Confirm the character count is
under 4096:
`.venv/bin/python -c "from config import Settings; from services.weekly_digest import build_digest; print(len(build_digest(Settings(_env_file='~/AlcarazAttackPipeline/.env')).as_message()))"`

- [ ] **Step 5: Open the rendered report**

Run: `cd ~/AlcarazAttackPipeline && .venv/bin/python -c "
from config import Settings
from services.digest_html import render_html
from services.digest_report import build_deep_report
s = Settings(_env_file='~/AlcarazAttackPipeline/.env')
open('/tmp/digest-preview.html','w').write(render_html(build_deep_report(s)))
print('written')"`
Read it and check the numbers against the ledgers before showing it to anyone.

- [ ] **Step 6: Commit any fixes**

```bash
git add -A
git commit -m "Fix what the full-suite run surfaced"
```

Do not merge to `claude/review-fixes` without asking; another session works in
that checkout and its branch tip moves.

---

## Notes for the implementer

- Work in the worktree at
  `~/AlcarazAttackPipeline/.claude/worktrees/video-publish-failure-2f87a1`.
  A PreToolUse hook denies edits to the main checkout, which is deliberate.
- Two import cycles are plausible and both have a stated resolution in Tasks 4
  and 9. Check with a bare `python -c "import ..."` rather than waiting for a
  test to surface it.
- `store.record(...)` in Tasks 6 and 9 is written from the field names on
  `YouTubePerformanceSnapshot`. Confirm the real method signature first and
  adjust the calls; do not change the snapshot model to fit the test.
