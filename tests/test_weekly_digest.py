"""Hermetic tests for the weekly digest."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from config import Settings
from models import Platform
from services.competitor_intelligence import (
    CompetitorIntelligenceStore,
    CompetitorVideo,
)
from services.digest_analysis import Finding
from services.digest_report import build_deep_report
from services.publish_ledger import PublishLedger
from services.telegram import TELEGRAM_MESSAGE_LIMIT
from services.weekly_digest import (
    MAX_SUMMARY_VIDEOS,
    MIN_OWNED_POSTS_FOR_CONFIDENCE,
    DigestReport,
    DigestSection,
    _actions_section,
    build_digest,
)
from services.youtube_performance import (
    YouTubePerformanceSnapshot,
    YouTubePerformanceStore,
)


NOW = datetime(2026, 8, 12, 12, 0, tzinfo=timezone.utc)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        mock_mode=True,
        youtube_derived_metrics_compliance_accepted=True,
        audit_runs_dir=tmp_path / "audit",
        publish_ledger_path=tmp_path / "publish.sqlite",
        youtube_performance_ledger_path=tmp_path / "performance.sqlite",
        render_telemetry_path=tmp_path / "render-telemetry.sqlite",
        competitor_intelligence_ledger_path=tmp_path / "competitors.sqlite",
        anthropic_spend_ledger_path=tmp_path / "api_spend.sqlite",
        _env_file=None,
    )


def _snapshot(
    video_id: str,
    *,
    views: int,
    retention: float | None,
    title: str,
    days_ago: int = 3,
) -> YouTubePerformanceSnapshot:
    published = NOW - timedelta(days=days_ago)
    return YouTubePerformanceSnapshot(
        video_id=video_id,
        thread_id="thread",
        source_platform=Platform.TIKTOK,
        source_key=f"tiktok:{video_id}",
        metadata_title=title,
        window_hours=24,
        published_at=published,
        fetched_at=NOW,
        views=views,
        likes=5,
        comments=1,
        average_view_percentage=retention,
        metrics_source="analytics_window",
    )


def _competitor(
    video_id: str,
    *,
    views: int,
    title: str,
    tags: tuple[str, ...],
    channel_id: str = "rival",
):
    return CompetitorVideo(
        video_id=video_id,
        channel_id=channel_id,
        channel_title=f"Rival Edits {channel_id}",
        channel_followers=40_000,
        title=title,
        description="",
        tags=tags,
        duration_seconds=30.0,
        view_count=views,
        like_count=10,
        comment_count=1,
        published_on="20260801",
    )


def _backdate_attempts(ledger: PublishLedger, observed_at: datetime) -> None:
    with sqlite3.connect(ledger.path) as connection:
        connection.execute(
            "UPDATE publish_attempts SET updated_at = ?",
            (observed_at.isoformat(),),
        )


def test_digest_says_when_it_has_too_little_to_go_on(tmp_path: Path) -> None:
    """A thin sample must be labelled, not presented in the same shape as a thick one."""

    settings = _settings(tmp_path)
    store = YouTubePerformanceStore(settings=settings)
    store.record(_snapshot("VideoAAAAAA", views=900, retention=45.0, title="A rally"))

    report = build_digest(settings, now=NOW)
    message = report.as_message()

    assert "provisional" in message
    assert f"{MIN_OWNED_POSTS_FOR_CONFIDENCE} before these compare" in message
    assert "no competitor channels captured yet" in message


def test_digest_reports_throughput_against_the_period_target(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    ledger = PublishLedger(settings=settings)
    for index in range(2):
        ledger.claim(
            thread_id=f"thread-{index}",
            source_platform=Platform.TIKTOK,
            source_key=f"tiktok:key-{index}",
            destination_platform=Platform.YOUTUBE_SHORTS,
            render_id=f"render-{index}",
            content_sha256=f"{index}" * 64,
        )
        ledger.mark_success(
            thread_id=f"thread-{index}",
            platform=Platform.YOUTUBE_SHORTS,
            render_id=f"render-{index}",
            url=f"https://youtube.com/shorts/vid{index}",
            publication_id=f"vid{index}",
        )
    _backdate_attempts(ledger, NOW - timedelta(days=2))

    report = build_digest(settings, now=NOW)
    message = report.as_message()

    assert "youtube_shorts: 2 of 7 published in 7 days" in message
    assert "tiktok: no scheduled publishing target" in message


def test_digest_proposes_a_tag_that_differs_from_what_we_already_do(tmp_path: Path) -> None:
    """A suggestion to keep doing what you already do is noise dressed as advice.

    Title-length advice used to come from this same setup through _proposals'
    own (now-deleted) length branch - it was asserted by substring match on
    "medium" in the rendered message. That branch is gone: title-length
    findings now come only from title_pattern_findings, in "Do this week"
    (see test_title_length_advice_appears_only_in_do_this_week below). What
    remains here, and is still _proposals' job, is the tag contrast.
    """

    settings = _settings(tmp_path)
    performance = YouTubePerformanceStore(settings=settings)
    # Our own titles are short: two words each.
    for index in range(3):
        performance.record(
            _snapshot(
                f"Own{index:08d}",
                views=500,
                retention=44.0,
                title="Medvedev point",
            )
        )

    competitors = CompetitorIntelligenceStore(settings=settings)
    videos = []
    for channel_id in ("rival-a", "rival-b"):
        videos.extend(
            _competitor(
                f"{channel_id}-low{index}",
                views=1_000,
                title="Big point",
                tags=("plain",),
                channel_id=channel_id,
            )
            for index in range(6)
        )
        videos.extend(
            _competitor(
                f"{channel_id}-high{index}",
                views=20_000,
                title="The rally that ended the whole match",
                tags=("plain", "clay season"),
                channel_id=channel_id,
            )
            for index in range(2)
        )
    for video in videos:
        competitors.record(video, observed_at=NOW)

    report = build_digest(settings, now=NOW)

    assert any("clay season" in proposal for proposal in report.proposals)
    assert not any("yours average" in proposal for proposal in report.proposals)


def test_digest_does_not_propose_a_tag_seen_on_only_one_channel(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    competitors = CompetitorIntelligenceStore(settings=settings)
    for index in range(8):
        competitors.record(
            _competitor(
                f"single-{index}",
                views=20_000 if index < 3 else 1_000,
                title="Big point",
                tags=(("novak djokovic",) if index < 3 else ()),
            ),
            observed_at=NOW,
        )

    report = build_digest(settings, now=NOW)

    assert not any("novak djokovic" in proposal for proposal in report.proposals)


def test_title_length_advice_appears_only_in_do_this_week(tmp_path: Path) -> None:
    """The same signal must not be said twice, in two voices.

    _proposals used to derive its own title-length line from these same
    ranked patterns, in its own words ("competitors' ... titles run ...;
    yours average ... words"). title_pattern_findings now supersedes it: the
    advice lives in "Do this week", and "Worth considering" (built from
    _proposals) must not repeat it in a different voice. "In the niche" is a
    plain ranking table rather than advice, so it is allowed to name the same
    pattern - only the imperative-voice proposal must not duplicate it.
    """

    settings = _settings(tmp_path)
    performance = YouTubePerformanceStore(settings=settings)
    for index in range(3):
        performance.record(
            _snapshot(f"Own{index:08d}", views=500, retention=44.0, title="Medvedev point")
        )

    competitors = CompetitorIntelligenceStore(settings=settings)
    videos = [
        *[
            _competitor(f"low{index}", views=1_000, title="Big point", tags=())
            for index in range(8)
        ],
        *[
            _competitor(
                f"high{index}",
                views=20_000,
                title="The rally that ended the whole match",
                tags=(),
            )
            for index in range(3)
        ],
    ]
    for video in videos:
        competitors.record(video, observed_at=NOW)

    report = build_digest(settings, now=NOW)
    do_this_week = next(
        section for section in report.sections if section.title == "Do this week"
    )

    assert any("5 to 8 words" in line for line in do_this_week.lines)
    assert not any(
        "5 to 8" in proposal or "length_medium" in proposal
        for proposal in report.proposals
    )
    assert not any("yours average" in proposal for proposal in report.proposals)


def test_competitor_section_reads_a_length_pattern_as_words_not_a_raw_token(
    tmp_path: Path,
) -> None:
    """The plain-text digest must not leak the internal `kind:pattern` token."""

    settings = _settings(tmp_path)
    competitors = CompetitorIntelligenceStore(settings=settings)
    for index in range(4):
        competitors.record(
            _competitor(f"short{index}", views=2_000, title="Two words", tags=()),
            observed_at=NOW,
        )
    competitors.record(
        _competitor(
            "filler", views=100, title="A somewhat longer competitor title", tags=()
        ),
        observed_at=NOW,
    )

    message = build_digest(settings, now=NOW).as_message()

    assert "length_short" not in message
    assert "title:length_short" not in message
    assert "4 words or fewer" in message


def test_message_drops_low_priority_sections_rather_than_cutting_the_tail() -> None:
    """Truncating the end would take the proposals, which are the actionable part."""

    report = DigestReport(
        generated_at=NOW,
        sections=(
            DigestSection(title="Published", lines=("keep me",), priority=100),
            DigestSection(
                title="In the niche",
                lines=tuple(f"filler line {index}" * 20 for index in range(40)),
                priority=10,
            ),
        ),
        proposals=("this must survive",),
    )

    message = report.as_message(limit=400)

    assert len(message) <= 400
    assert "keep me" in message
    assert "this must survive" in message
    assert "filler line" not in message


def test_message_stays_inside_the_transport_budget(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    competitors = CompetitorIntelligenceStore(settings=settings)
    for index in range(60):
        competitors.record(
            _competitor(
                f"vid{index}",
                views=1_000 + index,
                title=f"A very long competitor title number {index} " * 3,
                tags=tuple(f"tag-{index}-{position}" for position in range(20)),
            ),
            observed_at=NOW,
        )

    message = build_digest(settings, now=NOW).as_message()

    assert len(message) <= 4096


def test_digest_reads_no_network(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The digest is assembled from ledgers; sending is a separate, explicit step."""

    import httpx

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("weekly digest attempted a network request")

    monkeypatch.setattr(httpx.AsyncClient, "post", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "get", forbidden)

    report = build_digest(_settings(tmp_path), now=NOW)

    assert report.sections


def test_the_deep_report_reads_no_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same promise as build_digest: the weekly job reads ledgers, not the wire."""

    import httpx

    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("deep report attempted a network request")

    monkeypatch.setattr(httpx.AsyncClient, "post", forbidden)
    monkeypatch.setattr(httpx.AsyncClient, "get", forbidden)

    build_deep_report(_settings(tmp_path), now=NOW)


def test_digest_surfaces_drafts_waiting_on_the_creator(tmp_path: Path) -> None:
    """A draft is finished work that only the creator can turn into a post.

    Throughput counts publications, so a draft shows up nowhere: the line reads
    "0 of 7 published" and nothing says a finished video is sitting in the app
    waiting for one tap. That is the whole reason the drafted state exists.
    """

    settings = _settings(tmp_path)
    ledger = PublishLedger(settings=settings)
    ledger.claim(
        thread_id="thread-draft",
        source_platform=Platform.YOUTUBE_SHORTS,
        source_key="youtube_shorts:key-draft",
        destination_platform=Platform.TIKTOK,
        render_id="render-draft",
        content_sha256="d" * 64,
    )
    ledger.mark_drafted(
        thread_id="thread-draft",
        platform=Platform.TIKTOK,
        render_id="render-draft",
        publish_id="v_inbox_file~v2.1",
    )
    _backdate_attempts(ledger, NOW - timedelta(days=2))

    message = build_digest(settings, now=NOW).as_message()

    assert "tiktok: no scheduled publishing target" in message
    assert "1 waiting in your TikTok inbox" in message
    # Naming Drafts would send the creator to a screen this route never fills.
    assert "TikTok drafts" not in message


def test_digest_stays_quiet_about_drafts_when_there_are_none(tmp_path: Path) -> None:
    """The nudge only earns its line when there is something to act on."""

    message = build_digest(_settings(tmp_path), now=NOW).as_message()

    assert "waiting in your" not in message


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
            YouTubePerformanceSnapshot(
                video_id=f"video-{index:03d}",
                thread_id=f"thread-{index}",
                source_platform=Platform.TIKTOK,
                source_key=f"tiktok:{index}",
                metadata_title=f"Title {index}",
                window_hours=24,
                published_at=moment,
                fetched_at=moment + timedelta(hours=24),
                views=1000 + index,
                average_view_percentage=50.0,
            )
        )

    message = build_digest(settings, now=NOW).as_message()

    assert "Title 0" in message
    assert message.count("views") >= MAX_SUMMARY_VIDEOS
    assert "2 more in the attached report" in message


def test_the_message_names_the_attachment_it_comes_with(tmp_path: Path) -> None:
    """The reader has to know a report exists before they will look for it."""

    message = build_digest(_settings(tmp_path), now=NOW).as_message()

    assert "full report attached" in message.lower()


def test_do_this_week_survives_a_message_that_will_not_fit() -> None:
    """Under budget pressure the section that says what to change is kept."""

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


def test_digest_reports_claude_api_spend(tmp_path: Path) -> None:
    from decimal import Decimal

    from services.api_spend import RequestEstimate, ledger_from_settings

    settings = _settings(tmp_path)
    report = build_digest(settings, now=NOW)
    section = next(item for item in report.sections if item.title == "Claude API spend")
    assert section.lines == ("no Claude API calls recorded (budget $90)",)

    ledger = ledger_from_settings(settings, clock=lambda: NOW)
    ledger.settle_unknown(
        ledger.reserve(RequestEstimate("claude-sonnet-5-5", 1, 1, Decimal("0.25")), run_id="r"),
        "timeout",
    )
    report = build_digest(settings, now=NOW)
    section = next(item for item in report.sections if item.title == "Claude API spend")
    assert "$0.2500 spent" in section.lines[0]
    assert "projected month end $" in section.lines[1]
