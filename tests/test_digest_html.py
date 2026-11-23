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
        method_notes=("Trends compare recent uploads against older ones.",),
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


def test_competitor_listing_reads_a_length_pattern_as_words_not_a_raw_token() -> None:
    """A length pattern must read as words, next to sections that already do."""

    length_pattern = PatternScore(
        kind="title",
        pattern="length_short",
        samples=5,
        channels=2,
        median_outperformance=1.5,
    )

    html = render_html(_report(patterns=(length_pattern,)))

    assert "length_short" not in html
    assert "title:length_short" not in html
    assert "4 words or fewer" in html


def test_a_single_sample_pattern_is_not_pluralised() -> None:
    solo = PatternScore(
        kind="title",
        pattern="never wins",
        samples=1,
        channels=1,
        median_outperformance=1.2,
    )

    html = render_html(_report(patterns=(solo,)))

    assert "1 samples" not in html
    assert "1 channels" not in html
    assert "1 sample," in html
    assert "1 channel)" in html


def test_a_sub_point_retention_delta_does_not_render_as_negative_zero() -> None:
    """-0.4 rounds to "-0", which reads like a bug rather than a real number."""

    review = VideoReview(
        video_id="vid1",
        title="Alcaraz breaks serve",
        views=6056,
        retention=60.0,
        retention_delta=-0.4,
        duration_seconds=30.0,
        hook_text=None,
        origin_account=None,
    )

    html = render_html(_report(videos=(review,)))

    assert "-0 vs. median" not in html
    assert "about the same as your median" in html


def test_this_weeks_gaps_are_stated_and_not_buried_with_the_method_notes() -> None:
    """The line that varies must not sit inside three that never do."""

    gap = "No competitor captures yet, so there is not enough data to compare against."
    html = render_html(_report(gaps=(gap,)))

    assert gap in html
    gaps_at = html.index("No competitor captures yet")
    notes_at = html.index("Trends compare recent uploads")
    assert gaps_at < notes_at


def test_the_empty_actions_notice_renders_exactly_once() -> None:
    """`_do_this_week` already says it; `gaps` must not repeat it.

    An empty actions list is this channel's steady state, so this line is on
    the page most weeks - a reader who sees it twice will assume the page is
    broken rather than reading it as one fact stated once.
    """

    html = render_html(_report(actions=(), gaps=()))

    assert html.count("Nothing cleared the evidence bar this week.") == 1
