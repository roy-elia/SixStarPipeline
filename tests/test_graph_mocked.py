"""Mocked orchestration tests for the LangGraph pipeline."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from langchain_core.exceptions import OutputParserException
from langgraph.types import Command
from pydantic import HttpUrl

import graph as pipeline_graph
from agents import trend_intelligence
from config import Settings
from models import (
    ApprovalDecision,
    CreativeBrief,
    OptimizedMetadata,
    PipelineStage,
    PipelineState,
    Platform,
    PublicationResult,
    RenderProvider,
    RenderedAsset,
    SourceVideoAsset,
    SourceMediaAnalysis,
    SourceVisualAssessment,
    TikTokCreatorOptions,
    TikTokPostConsent,
    TikTokPrivacyLevel,
    VideoEditClip,
    WatermarkRepairQA,
    YouTubeChannelIdentity,
    YouTubePostDisclosure,
    YouTubePlaylist,
)
from services.audit import AuditService
from services.publish_ledger import PublishLedger
from services.source_quality import canonical_source_key
from services.highlight_miner import HighlightWindow
from services.media_analysis import (
    FOREIGN_WATERMARK_REJECTION_REASON,
    CandidateAnalysisResult,
    SourceCandidateRejection,
)
from services.media_analysis_cache import SourceAnalysisFailureBackoff, SourceRejectionCache
from services.rights_ledger import RightsGrant, RightsLedger
from services.tennis_calendar import TournamentContext
from services.telegram_review_registry import TelegramReviewLink, TelegramReviewRegistry
from services.source_matcher import (
    FrameFingerprint,
    SameMomentMatchResult,
    SameMomentProfile,
    SameMomentWindow,
)


@pytest.fixture
def source_asset() -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account="example_creator_i",
        video_url="https://cdn.example.com/source.mp4",
        view_count=100_000,
        comment_count=2_000,
        save_count=3_000,
        audio_id="sound-1",
        raw_transcript="Alcaraz steps inside the baseline and rips a return winner.",
    )


@pytest.fixture
def creative_brief(source_asset: SourceVideoAsset) -> CreativeBrief:
    return CreativeBrief(
        source=source_asset,
        hook_text="Alcaraz return winner",
        clips=[VideoEditClip(start_time=0, end_time=30, overlay_text=None)],
        fact_checks=[],
    )


def _youtube_candidate(
    source_id: str,
    *,
    account: str = "tennistv",
) -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account=account,
        video_url=f"https://www.youtube.com/shorts/{source_id}",
        source_id=source_id,
        duration_seconds=36,
        view_count=500_000,
        like_count=25_000,
        comment_count=800,
        save_count=0,
        audio_id=source_id,
        raw_transcript=(
            "Carlos Alcaraz saves match point with an unreal rally and passing shot winner."
        ),
    )


_SCOUT_RIGHTS_ACCOUNTS = frozenset(
    {"tennistv", "atptour", "example_creator_d", "wimbledon", "example_creator_e", "example_creator_i"}
)


def _clear_scout_rights(settings: Settings) -> None:
    """Grant every fake scout account so these tests exercise selection, not rights.

    A live scraper downloads real third-party media whatever the publisher route
    is, so the scout rights filter now runs on mock-publisher dry runs too.
    """

    ledger = RightsLedger(settings.rights_ledger_path)
    now = datetime.now(timezone.utc)
    for account in sorted(_SCOUT_RIGHTS_ACCOUNTS):
        for source_platform, destination_platform in (
            (Platform.YOUTUBE_SHORTS, Platform.TIKTOK),
            (Platform.TIKTOK, Platform.YOUTUBE_SHORTS),
        ):
            ledger.add(
                RightsGrant(
                    source_account=account,
                    source_platform=source_platform,
                    destination_platforms=frozenset({destination_platform}),
                    licensor="Test licensor",
                    evidence_reference="test-rights-record",
                    valid_from=now - timedelta(days=1),
                    valid_until=now + timedelta(days=1),
                    territories=frozenset({"worldwide"}),
                    derivative_edits_allowed=True,
                    commercial_use_allowed=True,
                    audio_cleared=True,
                    graphics_cleared=True,
                )
            )


def _youtube_fallback_settings(tmp_path) -> Settings:
    settings = Settings(
        mock_mode=True,
        mock_scraper=False,
        mock_renderer=True,
        source_analysis_enabled=True,
        audit_enabled=False,
        audit_runs_dir=tmp_path / "audit",
        publish_ledger_path=tmp_path / "publish.sqlite",
        scraper_cache_dir=tmp_path / "scraper-cache",
        youtube_apify_fallback_enabled=False,
        youtube_search_fallback_enabled=True,
        youtube_search_queries=["Carlos Alcaraz match point"],
        youtube_search_max_results_per_query=3,
        youtube_search_max_total_results=6,
        youtube_search_allowed_accounts={"tennistv", "atptour"},
        rights_ledger_path=tmp_path / "rights.sqlite",
        approved_source_accounts=_SCOUT_RIGHTS_ACCOUNTS,
        source_analysis_cache_dir=tmp_path / "analysis-cache",
        _env_file=None,
    )
    _clear_scout_rights(settings)
    return settings


@pytest.mark.asyncio
async def test_scout_explains_empty_named_profile_results(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    class EmptyScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "EmptyScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            assert accounts == ["missingprofile"]
            assert platform == Platform.TIKTOK
            return []

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "source_analysis_enabled": False,
            "youtube_search_fallback_enabled": False,
        }
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", EmptyScraper)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
            target_accounts=["missingprofile"],
        )
    )

    assert update["current_stage"] == PipelineStage.FAILED.value
    assert any(
        "No tiktok source videos were returned" in log
        and "missingprofile" in log
        for log in update["logs"]
    )


@pytest.mark.asyncio
async def test_scout_does_not_search_when_profile_pool_passes_media_selection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    profile = _youtube_candidate("profile001")
    events: list[str] = []

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            assert accounts == ["example_creator_b"]
            assert platform == Platform.YOUTUBE_SHORTS
            events.append("profiles")
            return [profile]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            raise AssertionError("accepted profile candidates must suppress fallback")

    class AcceptingAnalyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "AcceptingAnalyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
        ) -> tuple[list[SourceVideoAsset], list[str]]:
            events.append("analyze:" + ",".join(video.source_id or "" for video in videos))
            return videos, []

    settings = _youtube_fallback_settings(tmp_path)
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "SourceMediaAnalysisService", AcceptingAnalyzer)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_b"],
        )
    )

    assert update["current_stage"] == PipelineStage.SCOUTED.value
    assert [item["source_id"] for item in update["scouted_videos"]] == ["profile001"]
    assert events == ["profiles", "analyze:profile001"]
    # A local-only route can prove no paid Actor run was started, which lets
    # run_pipeline release the worst-case Apify reservation.
    assert update["paid_scrape_started"] is False


@pytest.mark.asyncio
async def test_scout_skips_sources_a_previous_verdict_already_rejected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """The verdict skip list must run before any candidate is downloaded."""

    stale = _youtube_candidate("stalereject")
    fresh = _youtube_candidate("freshcandidate")
    analyzed_ids: list[str] = []

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return [stale, fresh]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            return []

    class AcceptingAnalyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "AcceptingAnalyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
        ) -> tuple[list[SourceVideoAsset], list[str]]:
            analyzed_ids.extend(video.source_id or "" for video in videos)
            return videos, []

    settings = _youtube_fallback_settings(tmp_path)
    SourceRejectionCache(settings).record(
        stale,
        reason="combined media quality score is too low",
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "SourceMediaAnalysisService", AcceptingAnalyzer)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_b"],
        )
    )

    assert analyzed_ids == ["freshcandidate"]
    assert [item["source_id"] for item in update["scouted_videos"]] == [
        "freshcandidate"
    ]
    assert any(
        "rejected by an unexpired local analysis verdict" in log
        for log in update["logs"]
    )


@pytest.mark.asyncio
async def test_scout_does_not_spend_an_analysis_slot_on_a_deferred_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A source whose analysis keeps failing must not hold the bounded slots.

    Reviewer-flagged sources are never cached as verdicts, so on the VM the
    same ones ranked first and took every analysis slot each cycle while the
    candidates under them were never analysed.
    """

    failing = _youtube_candidate("failingsource")
    fresh = _youtube_candidate("freshcandidate")
    analyzed_ids: list[str] = []
    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={"source_analysis_candidate_limit": 1}
    )
    backoff = SourceAnalysisFailureBackoff(settings)

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return [failing, fresh]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            return []

    class AcceptingAnalyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "AcceptingAnalyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        def analysis_deferred(self, video: SourceVideoAsset) -> bool:
            return backoff.deferral(video) is not None

        async def analyze_candidates(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
        ) -> tuple[list[SourceVideoAsset], list[str]]:
            analyzed_ids.extend(video.source_id or "" for video in videos)
            return videos, []

    backoff.record_failure(failing)
    backoff.record_failure(failing)
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "SourceMediaAnalysisService", AcceptingAnalyzer)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_b"],
        )
    )

    assert analyzed_ids == ["freshcandidate"]
    assert [item["source_id"] for item in update["scouted_videos"]] == [
        "freshcandidate"
    ]
    assert any(
        "deferred after local analysis failed repeatedly" in log
        for log in update["logs"]
    )


@pytest.mark.asyncio
async def test_youtube_daily_goal_skips_source_rejected_in_telegram_today(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    rejected = _youtube_candidate("rejected001", account="example_creator_e").model_copy(
        update={
            "platform": Platform.TIKTOK,
            "video_url": HttpUrl(
                "https://www.tiktok.com/@example_creator_e/video/rejected001"
            ),
        }
    )
    accepted = _youtube_candidate("accepted002", account="example_creator_e").model_copy(
        update={
            "platform": Platform.TIKTOK,
            "video_url": HttpUrl(
                "https://www.tiktok.com/@example_creator_e/video/accepted002"
            ),
        }
    )
    analyzed_ids: list[str] = []

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return [rejected, accepted]

    class AcceptingAnalyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "AcceptingAnalyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
        ) -> tuple[list[SourceVideoAsset], list[str]]:
            analyzed_ids.extend(video.source_id or "" for video in videos)
            return videos, []

    registry_path = tmp_path / "telegram-reviews.sqlite"
    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "scheduler_youtube_daily_post_goal_enabled": True,
            "telegram_review_registry_path": registry_path,
        }
    )
    registry = TelegramReviewRegistry(registry_path)
    registry.register(
        TelegramReviewLink(
            message_id=501,
            thread_id="rejected-thread",
            render_id="rejected-render",
            content_sha256="a" * 64,
            approved=False,
            status="rejected",
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
            origin_account="example_creator_e",
            source_id="rejected001",
        )
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "SourceMediaAnalysisService", AcceptingAnalyzer)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
            target_accounts=["example_creator_e"],
        )
    )

    assert analyzed_ids == ["accepted002"]
    assert [item["source_id"] for item in update["scouted_videos"]] == [
        "accepted002"
    ]
    assert any(
        "rejected in Telegram earlier today" in log for log in update["logs"]
    )


@pytest.mark.asyncio
async def test_scout_can_mix_broad_youtube_search_with_profiles(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    profile = _youtube_candidate("profile002")
    broad_search = _youtube_candidate("search002", account="atptour")
    events: list[str] = []

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            events.append("profiles")
            return [profile]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            events.append("search")
            return [broad_search]

    class AcceptingAnalyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "AcceptingAnalyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
        ) -> tuple[list[SourceVideoAsset], list[str]]:
            events.append("analyze:" + ",".join(video.source_id or "" for video in videos))
            return videos, []

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={"youtube_search_primary_enabled": True}
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "SourceMediaAnalysisService", AcceptingAnalyzer)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_b"],
        )
    )

    assert {item["source_id"] for item in update["scouted_videos"]} == {
        "profile002",
        "search002",
    }
    assert events == ["profiles", "search", "analyze:profile002,search002"]


@pytest.mark.asyncio
async def test_scout_routes_mineable_long_source_through_local_analyzer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    long_source = _youtube_candidate("long001").model_copy(
        update={"duration_seconds": 360.0}
    )
    analyzed_durations: list[float | None] = []

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return [long_source]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            raise AssertionError("accepted mined candidates must suppress fallback")

    class AcceptingAnalyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "AcceptingAnalyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
        ) -> tuple[list[SourceVideoAsset], list[str]]:
            analyzed_durations.extend(video.duration_seconds for video in videos)
            return videos, ["Local highlight miner accepted one window."]

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "source_segment_mining_enabled": True,
            "source_segment_max_duration_seconds": 720,
        }
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "SourceMediaAnalysisService", AcceptingAnalyzer)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_b"],
        )
    )

    assert update["current_stage"] == PipelineStage.SCOUTED.value
    assert analyzed_durations == [360.0]
    assert update["scouted_videos"][0]["source_id"] == "long001"


@pytest.mark.asyncio
async def test_scout_caps_long_source_downloads_per_pool(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    long_sources = [
        _youtube_candidate(f"long{index:03d}").model_copy(
            update={"duration_seconds": 360.0}
        )
        for index in range(4)
    ]
    analyzed_ids: list[str] = []

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return long_sources

    class AcceptingAnalyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "AcceptingAnalyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
        ) -> tuple[list[SourceVideoAsset], list[str]]:
            analyzed_ids.extend(video.source_id or "" for video in videos)
            return videos[:1], []

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "source_segment_mining_enabled": True,
            "source_segment_max_duration_seconds": 720,
            "source_segment_candidate_limit": 2,
        }
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "SourceMediaAnalysisService", AcceptingAnalyzer)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_b"],
        )
    )

    assert analyzed_ids == ["long000", "long001"]
    assert any("bounded mining limit of 2" in log for log in update["logs"])


@pytest.mark.asyncio
async def test_scout_searches_after_empty_accepted_pool_and_deduplicates_initial_ids(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    initial_duplicate = _youtube_candidate("shared001")
    initial_rejected = _youtube_candidate("profile002")
    fallback_duplicate = _youtube_candidate("shared001", account="atptour")
    fallback_accepted = _youtube_candidate("fallback03", account="atptour")
    events: list[str] = []
    analyzer_instances = 0
    captured_as_of: list[object] = []
    captured_vision_limits: list[int | None] = []
    context = TournamentContext(
        name="Wimbledon",
        year=2026,
        phase="recent",
        source="calendar",
        event_id="wimbledon-2026",
    )

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            assert accounts == ["example_creator_b"]
            assert platform == Platform.YOUTUBE_SHORTS
            events.append("profiles")
            return [initial_duplicate, initial_rejected]

        def youtube_search_tournament_context(
            self,
            *,
            as_of: object,
        ) -> TournamentContext:
            captured_as_of.append(as_of)
            return context

        async def search_youtube_fallback_videos(
            self,
            *,
            as_of: object,
            tournament_context: TournamentContext | None,
        ) -> list[SourceVideoAsset]:
            captured_as_of.append(as_of)
            assert tournament_context is context
            events.append("search")
            return [fallback_duplicate, fallback_accepted]

    class RejectThenAcceptAnalyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            nonlocal analyzer_instances
            analyzer_instances += 1
            return None

        async def __aenter__(self) -> "RejectThenAcceptAnalyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
        ) -> tuple[list[SourceVideoAsset], list[str]]:
            captured_vision_limits.append(uncached_vision_limit)
            source_ids = [video.source_id or "" for video in videos]
            events.append("analyze:" + ",".join(source_ids))
            if "fallback03" in source_ids:
                return videos, ["Fallback media selection accepted one candidate."]
            return [], ["Initial profile media selection rejected every candidate."]

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "source_preview_enabled": True,
            "source_vision_enabled": True,
            "source_vision_candidate_limit": 4,
        }
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(
        pipeline_graph,
        "SourceMediaAnalysisService",
        RejectThenAcceptAnalyzer,
    )
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_b"],
        )
    )

    assert update["current_stage"] == PipelineStage.SCOUTED.value
    assert [item["source_id"] for item in update["scouted_videos"]] == ["fallback03"]
    assert events == [
        "profiles",
        "analyze:shared001,profile002",
        "search",
        "analyze:fallback03",
    ]
    assert analyzer_instances == 1
    assert len(captured_as_of) == 2
    assert captured_as_of[0] is captured_as_of[1]
    # One candidate costs one vision slot, so the main pool keeps three of the
    # four and the fallback search runs against a reserved pool of its own
    # instead of sharing (and finding empty) the already-spent main pool.
    assert captured_vision_limits == [3, 1]
    assert any("wimbledon-2026 (recent)" in log for log in update["logs"])


@pytest.mark.asyncio
async def test_scout_substitutes_clean_source_before_generic_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    branded = _youtube_candidate("branded01", account="example_creator_d")
    replacement = _youtube_candidate("official02", account="atptour")
    events: list[str] = []

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            events.append("profiles")
            return [branded]

        async def search_clean_youtube_replacements(
            self,
            source: SourceVideoAsset,
            *,
            as_of: object,
        ) -> list[SourceVideoAsset]:
            assert source.source_id == "branded01"
            assert as_of is not None
            events.append("clean-search")
            return [replacement]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            raise AssertionError("a clean replacement must suppress generic search")

    class WatermarkThenAcceptAnalyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "WatermarkThenAcceptAnalyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates_detailed(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
            preferred_windows: dict[str, HighlightWindow] | None = None,
        ) -> CandidateAnalysisResult:
            source_ids = [video.source_id or "" for video in videos]
            events.append("analyze:" + ",".join(source_ids))
            if source_ids == ["branded01"]:
                return CandidateAnalysisResult(
                    accepted=(),
                    logs=("Detected transient creator branding.",),
                    rejected=(
                        SourceCandidateRejection(
                            source=videos[0],
                            reason=FOREIGN_WATERMARK_REJECTION_REASON,
                        ),
                    ),
                )
            return CandidateAnalysisResult(
                accepted=tuple(videos),
                logs=("Replacement passed local media analysis.",),
                rejected=(),
            )

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "youtube_clean_source_substitution_enabled": True,
            "youtube_clean_replacement_max_sources": 1,
        }
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(
        pipeline_graph,
        "SourceMediaAnalysisService",
        WatermarkThenAcceptAnalyzer,
    )
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_d"],
        )
    )

    assert update["current_stage"] == PipelineStage.SCOUTED.value
    assert [item["source_id"] for item in update["scouted_videos"]] == [
        "official02"
    ]
    assert events == [
        "profiles",
        "analyze:branded01",
        "clean-search",
        "analyze:official02",
    ]
    assert any("was not edited, covered, or used" in log for log in update["logs"])


@pytest.mark.asyncio
async def test_scout_can_recover_from_second_branded_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    first_branded = _youtube_candidate("branded01", account="example_creator_d")
    second_branded = _youtube_candidate("branded02", account="example_creator_d")
    weak_official = _youtube_candidate("official01", account="atptour")
    accepted_official = _youtube_candidate("official02", account="tennistv")
    searched_sources: list[str] = []

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return [first_branded, second_branded]

        async def search_clean_youtube_replacements(
            self,
            source: SourceVideoAsset,
            *,
            as_of: object,
        ) -> list[SourceVideoAsset]:
            assert as_of is not None
            source_id = source.source_id or ""
            searched_sources.append(source_id)
            return [
                weak_official
                if source_id == "branded01"
                else accepted_official
            ]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            raise AssertionError("the second clean replacement must suppress fallback")

    class SecondSourceRecoveryAnalyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "SecondSourceRecoveryAnalyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates_detailed(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
            preferred_windows: dict[str, HighlightWindow] | None = None,
        ) -> CandidateAnalysisResult:
            source_ids = [video.source_id or "" for video in videos]
            if set(source_ids) == {"branded01", "branded02"}:
                return CandidateAnalysisResult(
                    accepted=(),
                    logs=("Both profile sources contain creator branding.",),
                    rejected=tuple(
                        SourceCandidateRejection(
                            source=video,
                            reason=FOREIGN_WATERMARK_REJECTION_REASON,
                        )
                        for video in videos
                    ),
                )
            return CandidateAnalysisResult(
                accepted=tuple(
                    video
                    for video in videos
                    if video.source_id == "official02"
                ),
                logs=("The second official replacement passed local analysis.",),
                rejected=tuple(
                    SourceCandidateRejection(
                        source=video,
                        reason="local quality gate rejected the first replacement",
                    )
                    for video in videos
                    if video.source_id != "official02"
                ),
            )

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "youtube_clean_source_substitution_enabled": True,
            "youtube_clean_replacement_max_sources": 2,
        }
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(
        pipeline_graph,
        "SourceMediaAnalysisService",
        SecondSourceRecoveryAnalyzer,
    )
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_d"],
        )
    )

    assert update["current_stage"] == PipelineStage.SCOUTED.value
    assert [item["source_id"] for item in update["scouted_videos"]] == [
        "official02"
    ]
    assert searched_sources == ["branded01", "branded02"]


@pytest.mark.asyncio
async def test_scout_visually_verifies_same_moment_before_quality_analysis(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    branded = _youtube_candidate("brandedvisual", account="example_creator_d")
    verified = _youtube_candidate(
        "verifiedofficial",
        account="wimbledon",
    ).model_copy(
        update={"published_at": datetime(2023, 8, 13, tzinfo=timezone.utc)}
    )
    lookalike = _youtube_candidate("lookalikeofficial", account="atptour")
    low_views = _youtube_candidate("lowviews", account="atptour").model_copy(
        update={"view_count": 10}
    )
    overlong = _youtube_candidate("overlong", account="tennistv").model_copy(
        update={"duration_seconds": 839}
    )
    profile = SameMomentProfile(
        context_terms=("roger federer", "wimbledon"),
        fingerprints=(FrameFingerprint(0, b"\x00", (0, 0, 0)),),
    )
    events: list[str] = []

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return [branded]

        async def search_clean_youtube_replacements(
            self,
            source: SourceVideoAsset,
            *,
            as_of: object,
        ) -> list[SourceVideoAsset]:
            assert source.raw_transcript.startswith("roger federer wimbledon")
            events.append("official-search")
            return [low_views, overlong, lookalike, verified]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            raise AssertionError("verified recovery must suppress generic fallback")

    class Analyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "Analyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates_detailed(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
            preferred_windows: dict[str, HighlightWindow] | None = None,
        ) -> CandidateAnalysisResult:
            source_ids = [video.source_id or "" for video in videos]
            events.append("analyze:" + ",".join(source_ids))
            if source_ids == ["brandedvisual"]:
                assert preferred_windows is None
                return CandidateAnalysisResult(
                    accepted=(),
                    logs=(),
                    rejected=(
                        SourceCandidateRejection(
                            source=videos[0],
                            reason=FOREIGN_WATERMARK_REJECTION_REASON,
                            match_profile=profile,
                        ),
                    ),
                )
            assert source_ids == ["verifiedofficial"]
            assert preferred_windows is not None
            assert preferred_windows["verifiedofficial"].start_time == 120
            assert preferred_windows["verifiedofficial"].end_time == 156
            return CandidateAnalysisResult(
                accepted=tuple(videos),
                logs=("Verified source passed full quality gates.",),
                rejected=(),
            )

    class Matcher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "Matcher":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        def enrich_source_context(
            self,
            source: SourceVideoAsset,
            observed_profile: SameMomentProfile,
        ) -> SourceVideoAsset:
            assert observed_profile == profile
            events.append("enrich")
            return source.model_copy(
                update={
                    "raw_transcript": (
                        "roger federer wimbledon " + source.raw_transcript
                    )
                }
            )

        async def match_candidates(
            self,
            observed_profile: SameMomentProfile,
            candidates: list[SourceVideoAsset],
        ) -> SameMomentMatchResult:
            assert observed_profile == profile
            assert candidates == [lookalike, verified]
            events.append("visual-match")
            return SameMomentMatchResult(
                matches=(verified,),
                logs=("Visually rejected the unrelated official result.",),
                preferred_windows=(
                    SameMomentWindow(
                        source_key="verifiedofficial",
                        start_time=120,
                        end_time=156,
                        similarity=0.91,
                    ),
                ),
            )

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "youtube_clean_source_substitution_enabled": True,
            "youtube_same_moment_match_enabled": True,
        }
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "SourceMediaAnalysisService", Analyzer)
    monkeypatch.setattr(pipeline_graph, "SameMomentMatcher", Matcher)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_d"],
        )
    )

    assert update["current_stage"] == PipelineStage.SCOUTED.value
    assert [item["source_id"] for item in update["scouted_videos"]] == [
        "verifiedofficial"
    ]
    assert events == [
        "analyze:brandedvisual",
        "enrich",
        "official-search",
        "visual-match",
        "analyze:verifiedofficial",
    ]
    assert any("Clean-source prefilter" in log for log in update["logs"])


@pytest.mark.asyncio
async def test_scout_mines_distinct_official_alternative_after_camera_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    branded = _youtube_candidate("brandedangle", account="example_creator_d")
    official = _youtube_candidate(
        "officialangle",
        account="tennistv",
    ).model_copy(
        update={"published_at": datetime(2026, 7, 13, tzinfo=timezone.utc)}
    )
    profile = SameMomentProfile(
        context_terms=("jannik sinner", "canadian open toronto"),
        fingerprints=(FrameFingerprint(0, b"\x00", (0, 0, 0)),),
    )
    events: list[str] = []

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return [branded]

        async def search_clean_youtube_replacements(
            self,
            source: SourceVideoAsset,
            *,
            as_of: object,
        ) -> list[SourceVideoAsset]:
            events.append("official-search")
            return [official]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            raise AssertionError("accepted official alternative suppresses fallback")

    class Analyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "Analyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates_detailed(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
            preferred_windows: dict[str, HighlightWindow] | None = None,
        ) -> CandidateAnalysisResult:
            source_ids = [video.source_id or "" for video in videos]
            events.append("analyze:" + ",".join(source_ids))
            if source_ids == ["brandedangle"]:
                return CandidateAnalysisResult(
                    accepted=(),
                    logs=(),
                    rejected=(
                        SourceCandidateRejection(
                            source=videos[0],
                            reason=FOREIGN_WATERMARK_REJECTION_REASON,
                            match_profile=profile,
                        ),
                    ),
                )
            assert source_ids == ["officialangle"]
            assert preferred_windows is None
            return CandidateAnalysisResult(
                accepted=tuple(videos),
                logs=("Distinct official highlight passed quality gates.",),
                rejected=(),
            )

    class Matcher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "Matcher":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        def enrich_source_context(
            self,
            source: SourceVideoAsset,
            observed_profile: SameMomentProfile,
        ) -> SourceVideoAsset:
            return source

        async def match_candidates(
            self,
            observed_profile: SameMomentProfile,
            candidates: list[SourceVideoAsset],
        ) -> SameMomentMatchResult:
            assert candidates == [official]
            events.append("camera-mismatch")
            return SameMomentMatchResult(
                matches=(),
                logs=("Official source used a different camera angle.",),
            )

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "youtube_clean_source_substitution_enabled": True,
            "youtube_same_moment_match_enabled": True,
            "youtube_official_alternative_enabled": True,
            # The official upload is pinned to 2026-07-13; without this the
            # default 90-day age gate rejected it from 2026-10-11 onwards.
            "max_source_age_days": 3650,
        }
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "SourceMediaAnalysisService", Analyzer)
    monkeypatch.setattr(pipeline_graph, "SameMomentMatcher", Matcher)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_d"],
        )
    )

    assert update["current_stage"] == PipelineStage.SCOUTED.value
    assert [item["source_id"] for item in update["scouted_videos"]] == [
        "officialangle"
    ]
    assert events == [
        "analyze:brandedangle",
        "official-search",
        "camera-mismatch",
        "analyze:officialangle",
    ]
    assert any("distinct quality-approved official" in log for log in update["logs"])


@pytest.mark.asyncio
async def test_same_moment_recovery_fails_closed_without_source_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    branded = _youtube_candidate("noprofile", account="example_creator_d")

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return [branded]

        async def search_clean_youtube_replacements(
            self,
            source: SourceVideoAsset,
            *,
            as_of: object,
        ) -> list[SourceVideoAsset]:
            raise AssertionError("search must not run without a visual profile")

    class Analyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "Analyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates_detailed(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
        ) -> CandidateAnalysisResult:
            return CandidateAnalysisResult(
                accepted=(),
                logs=(),
                rejected=(
                    SourceCandidateRejection(
                        source=videos[0],
                        reason=FOREIGN_WATERMARK_REJECTION_REASON,
                    ),
                ),
            )

    class Matcher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "Matcher":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "youtube_search_fallback_enabled": False,
            "youtube_clean_source_substitution_enabled": True,
            "youtube_same_moment_match_enabled": True,
        }
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "SourceMediaAnalysisService", Analyzer)
    monkeypatch.setattr(pipeline_graph, "SameMomentMatcher", Matcher)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_d"],
        )
    )

    assert update["current_stage"] == PipelineStage.FAILED.value
    assert any("no safe local same-moment profile" in log for log in update["logs"])


@pytest.mark.asyncio
async def test_clean_source_substitution_cannot_bypass_reuse_rights(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    branded = _youtube_candidate("rightsbrand", account="licensed")
    replacement = _youtube_candidate("norights02", account="atptour")

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return [branded]

        async def search_clean_youtube_replacements(
            self,
            source: SourceVideoAsset,
            *,
            as_of: object,
        ) -> list[SourceVideoAsset]:
            return [replacement]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            raise AssertionError("generic search must not route around missing rights")

    class WatermarkAnalyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "WatermarkAnalyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates_detailed(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
        ) -> CandidateAnalysisResult:
            assert [video.source_id for video in videos] == ["rightsbrand"]
            return CandidateAnalysisResult(
                accepted=(),
                logs=(),
                rejected=(
                    SourceCandidateRejection(
                        source=videos[0],
                        reason=FOREIGN_WATERMARK_REJECTION_REASON,
                    ),
                ),
            )

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "mock_publisher": False,
            "source_rights_confirmed": True,
            "approved_source_accounts": frozenset({"licensed"}),
            "rights_ledger_path": tmp_path / "rights.sqlite",
            "youtube_clean_source_substitution_enabled": True,
        }
    )
    now = datetime.now(timezone.utc)
    RightsLedger(settings.rights_ledger_path).add(
        RightsGrant(
            source_account="licensed",
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platforms=frozenset({Platform.TIKTOK}),
            licensor="Test licensor",
            evidence_reference="test-rights-record",
            valid_from=now - timedelta(days=1),
            valid_until=now + timedelta(days=1),
            territories=frozenset({"worldwide"}),
            derivative_edits_allowed=True,
            commercial_use_allowed=True,
            audio_cleared=True,
            graphics_cleared=True,
        )
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(
        pipeline_graph,
        "SourceMediaAnalysisService",
        WatermarkAnalyzer,
    )
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["licensed"],
        )
    )

    assert update["current_stage"] == PipelineStage.FAILED.value
    assert any("reuse-rights" in log for log in update["logs"])


@pytest.mark.asyncio
async def test_scout_does_not_search_around_reuse_rights_rejection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    unauthorized = _youtube_candidate("rights001", account="unlicensed")

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return [unauthorized]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            raise AssertionError("fallback must not route around missing rights")

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "mock_publisher": False,
            "source_rights_confirmed": True,
            "source_analysis_enabled": False,
            "approved_source_accounts": frozenset({"licensed"}),
            "rights_ledger_path": tmp_path / "rights.sqlite",
        }
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["unlicensed"],
        )
    )

    assert update["current_stage"] == PipelineStage.FAILED.value
    assert any("reuse-rights controls" in log for log in update["logs"])
    assert any("unlicensed" in log for log in update["logs"])


@pytest.mark.asyncio
async def test_backup_accounts_are_not_scraped_when_primaries_succeed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Backups are an escalation, never a blended pool."""

    primary = _youtube_candidate("primary001")
    requested_accounts: list[list[str]] = []

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            requested_accounts.append(list(accounts))
            return [primary]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            raise AssertionError("an accepted primary must suppress every recovery")

    class AcceptingAnalyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "AcceptingAnalyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
        ) -> tuple[list[SourceVideoAsset], list[str]]:
            return videos, []

    settings = _youtube_fallback_settings(tmp_path)
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "SourceMediaAnalysisService", AcceptingAnalyzer)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_b"],
            backup_accounts=["example_creator_d"],
        )
    )

    assert update["current_stage"] == PipelineStage.SCOUTED.value
    assert [item["source_id"] for item in update["scouted_videos"]] == ["primary001"]
    assert requested_accounts == [["example_creator_b"]]
    assert not any("escalating to" in log for log in update["logs"])


@pytest.mark.asyncio
async def test_backup_accounts_run_in_the_same_cycle_when_primaries_produce_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A wasted primary pass must not waste the whole cycle."""

    primary_rejected = _youtube_candidate("primary002")
    shared = _youtube_candidate("shared777")
    backup_accepted = _youtube_candidate("backup003", account="atptour")
    requested_accounts: list[list[str]] = []
    captured_vision_limits: list[int | None] = []
    analyzer_instances = 0

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            requested_accounts.append(list(accounts))
            if accounts == ["example_creator_b"]:
                return [primary_rejected, shared]
            return [shared, backup_accepted]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            raise AssertionError("an accepted backup must suppress the broad search")

    class RejectThenAcceptAnalyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            nonlocal analyzer_instances
            analyzer_instances += 1
            return None

        async def __aenter__(self) -> "RejectThenAcceptAnalyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
        ) -> tuple[list[SourceVideoAsset], list[str]]:
            captured_vision_limits.append(uncached_vision_limit)
            source_ids = [video.source_id or "" for video in videos]
            if "backup003" in source_ids:
                return videos, []
            return [], []

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "source_vision_enabled": True,
            "source_vision_candidate_limit": 5,
        }
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(
        pipeline_graph,
        "SourceMediaAnalysisService",
        RejectThenAcceptAnalyzer,
    )
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_b"],
            backup_accounts=["example_creator_d", "wimbledon"],
        )
    )

    assert update["current_stage"] == PipelineStage.SCOUTED.value
    assert [item["source_id"] for item in update["scouted_videos"]] == ["backup003"]
    # One scout invocation, both tiers, and the backup profiles were fetched as
    # a separate request rather than blended into the primary pool.
    assert requested_accounts == [["example_creator_b"], ["example_creator_d", "wimbledon"]]
    assert analyzer_instances == 1
    assert any(
        "1 primary source account(s) produced no quality-approved clip" in log
        and "escalating to 2 backup account(s)" in log
        for log in update["logs"]
    )
    assert any(
        "Filtered 1 backup results already seen in primary-profile discovery" in log
        for log in update["logs"]
    )
    assert any(
        "came from the backup account tier" in log for log in update["logs"]
    )
    # The backup pass gets a reserved slot of its own: it neither starves the
    # main pool nor double-charges it. Five slots minus one fallback reserve
    # minus one backup reserve leaves three for the primary pool.
    assert captured_vision_limits == [3, 1]


@pytest.mark.asyncio
async def test_backup_accounts_cannot_bypass_the_reuse_rights_gate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """The backup tier goes through the same qualification gates as primaries."""

    primary_rejected = _youtube_candidate("primary004", account="licensed")
    unlicensed_backup = _youtube_candidate("backup005", account="unlicensed")

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            if accounts == ["licensed"]:
                return [primary_rejected]
            return [unlicensed_backup]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            return []

    class RejectingAnalyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "RejectingAnalyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
        ) -> tuple[list[SourceVideoAsset], list[str]]:
            assert all(video.source_id != "backup005" for video in videos), (
                "an unlicensed backup must never reach media analysis"
            )
            return [], []

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "mock_publisher": False,
            "source_rights_confirmed": True,
            "approved_source_accounts": frozenset({"licensed"}),
            "rights_ledger_path": tmp_path / "backup-rights.sqlite",
        }
    )
    now = datetime.now(timezone.utc)
    RightsLedger(settings.rights_ledger_path).add(
        RightsGrant(
            source_account="licensed",
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platforms=frozenset({Platform.TIKTOK}),
            licensor="Test licensor",
            evidence_reference="test-rights-record",
            valid_from=now - timedelta(days=1),
            valid_until=now + timedelta(days=1),
            territories=frozenset({"worldwide"}),
            derivative_edits_allowed=True,
            commercial_use_allowed=True,
            audio_cleared=True,
            graphics_cleared=True,
        )
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "SourceMediaAnalysisService", RejectingAnalyzer)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["licensed"],
            backup_accounts=["unlicensed"],
        )
    )

    assert update["current_stage"] == PipelineStage.FAILED.value
    assert any("escalating to 1 backup account(s)" in log for log in update["logs"])
    assert any(
        "outside the approved reuse-rights account list" in log
        and "unlicensed" in log
        for log in update["logs"]
    )
    assert not any(
        item.get("source_id") == "backup005"
        for item in update.get("scouted_videos", [])
    )


@pytest.mark.asyncio
async def test_quality_rejections_still_reach_the_backup_tier(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A pool the quality gates emptied is not a rights-only exhaustion.

    The flag was computed from the candidates that *reached* the rights filter,
    so whenever the last survivor of the quality gates happened to be
    unlicensed it read as "excluded only by reuse-rights". On the live
    youtube_to_tiktok route that was every cycle: 23 candidates fell to the
    view floor, the engagement floor and the age ceiling, one Wimbledon clip
    was rights-rejected, and the backup tier - which does hold rights and does
    produce candidates - was never tried. No TikTok post was ever proposed.
    """

    thin = _youtube_candidate("thin900", account="licensed").model_copy(
        update={"view_count": 12, "like_count": 0, "comment_count": 0}
    )
    # The live pool also carried a candidate inside the SOURCE_MIN_AGE_DAYS
    # hold, which drives the sibling "held only by age" guard down the same
    # chain. Both have to stand down before the backup tier is reachable.
    fresh = _youtube_candidate("fresh900", account="licensed").model_copy(
        update={"published_at": datetime.now(timezone.utc) - timedelta(hours=6)}
    )
    unauthorized = _youtube_candidate("rights900", account="unlicensed")
    backup = _youtube_candidate("backup900", account="licensed")
    tiers: list[list[str]] = []

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            tiers.append(list(accounts))
            if accounts == ["licensed"]:
                return [backup]
            return [thin, fresh, unauthorized]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            return []

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "mock_publisher": False,
            "source_rights_confirmed": True,
            "source_analysis_enabled": False,
            "approved_source_accounts": frozenset({"licensed"}),
            "rights_ledger_path": tmp_path / "quality-then-rights.sqlite",
            # The live route's own numbers.
            "min_source_view_count": 15_000,
            "source_min_age_days": 7.0,
        }
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["primary"],
            backup_accounts=["licensed"],
        )
    )

    assert ["licensed"] in tiers, (
        "the backup tier must be tried when quality gates, not rights, emptied "
        f"the primary pool; tiers tried: {tiers}"
    )


@pytest.mark.asyncio
async def test_rights_only_exhaustion_of_primaries_does_not_escalate_to_backups(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A rights rejection must never trigger a wider search, backups included."""

    unauthorized = _youtube_candidate("rights900", account="unlicensed")

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            assert accounts == ["unlicensed"], (
                "a rights-only exhaustion must not reach the backup tier"
            )
            return [unauthorized]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            raise AssertionError("fallback must not route around missing rights")

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "mock_publisher": False,
            "source_rights_confirmed": True,
            "source_analysis_enabled": False,
            "approved_source_accounts": frozenset({"licensed"}),
            "rights_ledger_path": tmp_path / "rights-only.sqlite",
        }
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["unlicensed"],
            backup_accounts=["licensed"],
        )
    )

    assert update["current_stage"] == PipelineStage.FAILED.value
    assert any(
        "Backup source accounts were not tried because the primary sources "
        "were excluded only by reuse-rights controls" in log
        for log in update["logs"]
    )
    assert not any("escalating to" in log for log in update["logs"])


@pytest.mark.asyncio
async def test_age_held_primaries_do_not_escalate_to_the_backup_tier(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Waiting is not the same as exhausted.

    When every primary candidate is inside the SOURCE_MIN_AGE_DAYS hold the
    sources exist and are licensed, they are simply not due yet. Escalating
    would spend the backup tier on a scheduling pause and post from the backups
    more often than the operator configured.
    """

    fresh = _youtube_candidate("held900", account="tennistv").model_copy(
        update={"published_at": datetime.now(timezone.utc) - timedelta(hours=6)}
    )

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            assert accounts == ["tennistv"], (
                "an age hold must not reach the backup tier"
            )
            return [fresh]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            raise AssertionError("an age hold must not widen the search either")

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "source_analysis_enabled": False,
            "source_min_age_days": 7.0,
        }
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["tennistv"],
            backup_accounts=["example_creator_e"],
        )
    )

    assert update["current_stage"] == PipelineStage.FAILED.value
    assert any(
        "held by the source age schedule, not exhausted" in log
        for log in update["logs"]
    )
    assert not any("escalating to" in log for log in update["logs"])


@pytest.mark.asyncio
async def test_preflight_node_drops_an_unusable_backup_and_keeps_the_route_running(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A lapsed BACKUP grant must cost that account, not the whole route.

    The dropped account is removed from the state, so it is never scraped, and
    the surviving primary tier still runs.
    """

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "approved_source_accounts": frozenset({"licensed", "lapsed_backup"}),
            "rights_ledger_path": tmp_path / "preflight-drop.sqlite",
            # Keeps the host's OCR engine out of a test about backup rights.
            "source_analysis_enabled": False,
        }
    )
    now = datetime.now(timezone.utc)
    RightsLedger(settings.rights_ledger_path).add(
        RightsGrant(
            source_account="licensed",
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platforms=frozenset({Platform.TIKTOK}),
            licensor="Test licensor",
            evidence_reference="test-rights-record",
            valid_from=now - timedelta(days=1),
            valid_until=now + timedelta(days=1),
            territories=frozenset({"worldwide"}),
            derivative_edits_allowed=True,
            commercial_use_allowed=True,
            audio_cleared=True,
            graphics_cleared=True,
        )
    )
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.preflight_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["licensed"],
            backup_accounts=["lapsed_backup", "unknown_backup"],
        )
    )

    assert update.get("current_stage") != PipelineStage.FAILED.value
    assert update["backup_accounts"] == []
    assert any(
        "WARNING: dropped 2 unusable backup source profile(s)" in log
        for log in update["logs"]
    )
    assert any("lapsed_backup" in log for log in update["logs"])


@pytest.mark.asyncio
async def test_preflight_node_still_fails_on_an_unusable_primary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A primary without cover fails the run before any discovery request."""

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "approved_source_accounts": frozenset({"licensed_backup"}),
            "rights_ledger_path": tmp_path / "preflight-primary.sqlite",
        }
    )
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.preflight_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["unlicensed_primary"],
            backup_accounts=["licensed_backup"],
        )
    )

    assert update["current_stage"] == PipelineStage.FAILED.value
    assert any("Preflight failed" in log for log in update["logs"])
    assert "backup_accounts" not in update


@pytest.mark.asyncio
async def test_rights_exhaustion_in_the_backup_pass_still_suppresses_wider_search(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Reassigning ``selection`` to the backup tier must not lose a tier's rights
    verdict.

    The branch that decides whether to run the free YouTube fallback search
    reads one accumulated flag, so a rights-only exhaustion in ANY tier tried
    this cycle keeps suppressing the wider search. Otherwise the reuse-rights
    gate becomes a routing hint: run out of rights, get a broader search.
    """

    # The primary is dropped for a NON-rights reason, so the backup pass is
    # allowed to run at all; the backup is then blocked purely by rights.
    primary_licensed = _youtube_candidate("primary900", account="licensed")
    unlicensed_backup = _youtube_candidate("backup900", account="unlicensed")

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            if accounts == ["licensed"]:
                return [primary_licensed]
            return [unlicensed_backup]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            raise AssertionError(
                "a rights-only exhaustion must never widen the search"
            )

    class RejectingAnalyzer:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "RejectingAnalyzer":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def analyze_candidates(
            self,
            videos: list[SourceVideoAsset],
            *,
            uncached_vision_limit: int | None = None,
        ) -> tuple[list[SourceVideoAsset], list[str]]:
            return [], ["Rejected on local media quality, not rights."]

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "mock_publisher": False,
            "source_rights_confirmed": True,
            "approved_source_accounts": frozenset({"licensed"}),
            "rights_ledger_path": tmp_path / "backup-rights-flag.sqlite",
        }
    )
    now = datetime.now(timezone.utc)
    RightsLedger(settings.rights_ledger_path).add(
        RightsGrant(
            source_account="licensed",
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platforms=frozenset({Platform.TIKTOK}),
            licensor="Test licensor",
            evidence_reference="test-rights-record",
            valid_from=now - timedelta(days=1),
            valid_until=now + timedelta(days=1),
            territories=frozenset({"worldwide"}),
            derivative_edits_allowed=True,
            commercial_use_allowed=True,
            audio_cleared=True,
            graphics_cleared=True,
        )
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "SourceMediaAnalysisService", RejectingAnalyzer)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["licensed"],
            backup_accounts=["unlicensed"],
        )
    )

    assert update["current_stage"] == PipelineStage.FAILED.value
    # The backup pass ran (so the flag came from the backup tier's verdict)...
    assert any("escalating to 1 backup account(s)" in log for log in update["logs"])
    # ...and the wider search was still suppressed by the rights verdict.
    assert any(
        "fallback search was not run because the preferred sources were "
        "excluded only by reuse-rights controls" in log
        for log in update["logs"]
    )


@pytest.mark.asyncio
async def test_backup_scrape_flag_reports_whether_the_second_pass_ran(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Budget settlement refunds the reserved second discovery pass on an
    explicit False, so scout must report the flag on every exit path."""

    primary = _youtube_candidate("primary950")

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return [primary] if accounts == ["example_creator_b"] else []

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            return []

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={"source_analysis_enabled": False, "mock_renderer": True}
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_b"],
            backup_accounts=["example_creator_d"],
        )
    )

    # The primary succeeded, so the second reserved pass was never spent.
    assert update["current_stage"] == PipelineStage.SCOUTED.value
    assert update["backup_scrape_started"] is False


@pytest.mark.asyncio
async def test_published_source_is_never_reselected_for_that_destination(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """Regression guard for the existing repetition guarantee.

    The publish ledger is the durable record: a successful attempt holds
    UNIQUE (source_platform, source_key, destination_platform), and Scout
    excludes every successful source key before a candidate can be selected.
    Because the ledger is a file on disk and Scout reloads it on each
    invocation, this holds across process restarts and checkpoint resumes just
    as it does inside one process. Nothing here is a second mechanism - the
    test only proves the one that exists.
    """

    republished = _youtube_candidate("already-posted")
    fresh = _youtube_candidate("never-posted")
    ledger_path = tmp_path / "repetition.sqlite"

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return [republished, fresh]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            return []

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "source_analysis_enabled": False,
            "publish_ledger_path": ledger_path,
        }
    )

    # A previous cycle, in a previous process: claim and publish the source.
    previous_cycle_ledger = PublishLedger(settings=settings)
    published_key = canonical_source_key(republished)
    previous_cycle_ledger.claim(
        thread_id="previous-thread",
        source_platform=Platform.YOUTUBE_SHORTS,
        source_key=published_key,
        destination_platform=Platform.TIKTOK,
        render_id="render-previous",
        content_sha256="a" * 64,
    )
    previous_cycle_ledger.mark_success(
        "previous-thread",
        Platform.TIKTOK,
        "render-previous",
        "https://www.tiktok.com/@example_creator_u/video/1",
    )

    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["tennistv"],
        )
    )

    assert update["current_stage"] == PipelineStage.SCOUTED.value
    assert [item["source_id"] for item in update["scouted_videos"]] == ["never-posted"]
    assert any(
        "Filtered 1 sources already published or queued for tiktok" in log
        for log in update["logs"]
    )
    # A fresh reader - the stand-in for a later process or a checkpoint resume -
    # sees the same durable exclusion.
    assert PublishLedger(settings=settings).successful_source_keys(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
    ) == {published_key}
    # And the ledger's UNIQUE (source_platform, source_key, destination_platform)
    # refuses to hand out a second claim, so even a bug upstream of the Scout
    # filter cannot turn into a repeat post.
    second_claim = PublishLedger(settings=settings).claim(
        thread_id="new-thread",
        source_platform=Platform.YOUTUBE_SHORTS,
        source_key=published_key,
        destination_platform=Platform.TIKTOK,
        render_id="render-new",
        content_sha256="b" * 64,
    )
    assert second_claim["claimed"] is False
    assert second_claim["status"] == "success"


@pytest.mark.asyncio
async def test_unreconciled_upload_is_not_reselected_for_that_destination(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A timed-out upload holds its source until an operator settles it.

    claim() refuses the source while its needs_reconciliation row exists, so
    Scout picking it again only buys a render and an approval that the publish
    node then blocks. On 2026-10-06 one ConnectTimeout did that three times.
    """

    stuck = _youtube_candidate("timed-out")
    fresh = _youtube_candidate("never-posted")

    class FakeScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return [stuck, fresh]

        async def search_youtube_fallback_videos(
            self,
            **_kwargs: object,
        ) -> list[SourceVideoAsset]:
            return []

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "source_analysis_enabled": False,
            "publish_ledger_path": tmp_path / "reconciliation.sqlite",
        }
    )
    previous_cycle_ledger = PublishLedger(settings=settings)
    previous_cycle_ledger.claim(
        thread_id="previous-thread",
        source_platform=Platform.YOUTUBE_SHORTS,
        source_key=canonical_source_key(stuck),
        destination_platform=Platform.TIKTOK,
        render_id="render-previous",
        content_sha256="a" * 64,
    )
    previous_cycle_ledger.mark_needs_reconciliation(
        "previous-thread",
        Platform.TIKTOK,
        "render-previous",
        "ConnectTimeout",
    )

    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraper)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["tennistv"],
        )
    )

    assert update["current_stage"] == PipelineStage.SCOUTED.value
    assert [item["source_id"] for item in update["scouted_videos"]] == ["never-posted"]


def test_canonical_source_key_is_stable_across_the_analysis_paths() -> None:
    """The key a publish is recorded under must be the key discovery computes.

    The preview and full-download paths both reach the candidate through
    ``model_copy`` updates that touch duration, dimensions and media analysis -
    never ``platform``, ``source_id`` or ``video_url`` - so a re-discovered
    video maps to the same key and stays excluded.
    """

    discovered = _youtube_candidate("stable123")
    after_preview = discovered.model_copy(
        update={"media_analysis": None, "duration_seconds": 41.0}
    )
    after_full_download = discovered.model_copy(
        update={"duration_seconds": 41.0, "source_width": 1080, "source_height": 1920}
    )
    # Provider query noise on the URL must not create a second identity either.
    requeried = discovered.model_copy(
        update={
            "video_url": "https://www.youtube.com/shorts/stable123?feature=share",
            "view_count": discovered.view_count + 5_000,
        }
    )

    keys = {
        canonical_source_key(video)
        for video in (discovered, after_preview, after_full_download, requeried)
    }
    assert keys == {"youtube_shorts:stable123"}


@pytest.mark.asyncio
async def test_optimizer_repairs_over_limit_local_model_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    raw_output = json.dumps(
        {
            "platform": "tiktok",
            "title": "Alcaraz controls the clay point with perfect timing " * 3,
            "caption": "How does Alcaraz read this point so early?",
            "hashtags": [
                "tennis",
                "#alcaraz",
                "#Alcaraz",
                " ",
                "#clay court",
                "#" + "x" * 80,
                "#one",
                "#two",
                "#three",
                "#four",
                "#five",
                "#six",
            ],
        }
    )

    class InvalidStructuredLlm:
        async def ainvoke(self, _prompt: object) -> object:
            raise OutputParserException(
                "title exceeded the schema limit",
                llm_output=raw_output,
            )

    monkeypatch.setattr(
        pipeline_graph,
        "create_structured_llm",
        lambda *_args, **_kwargs: InvalidStructuredLlm(),
    )
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(
            mock_mode=True,
            mock_optimizer=False,
            llm_provider="ollama",
            audit_enabled=False,
            audit_runs_dir=tmp_path,
            _env_file=None,
        ),
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        scouted_videos=[creative_brief.source],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-optimizer-repair",
            output_path="runs/render-optimizer-repair/video.mp4",
            content_sha256="b" * 64,
        ),
    )

    update = await pipeline_graph.optimize_node(state)

    metadata = OptimizedMetadata.model_validate(update["optimized_metadata"]["tiktok"])
    assert metadata.platform == Platform.TIKTOK
    assert len(metadata.title) == 100
    # Five hashtags on either platform, most specific first: a named player
    # outranks the broad floor, which is what the tag is competing on.
    assert len(metadata.hashtags) == 5
    assert metadata.hashtags[0] == "#Alcaraz"
    assert "#tennis" in metadata.hashtags
    assert metadata.hashtags.count("#Alcaraz") == 1
    assert all(len(hashtag) <= 50 for hashtag in metadata.hashtags)
    assert "normalized local model metadata" in update["logs"][-1]


@pytest.mark.parametrize(
    ("players", "expected"),
    [
        # A mixed draw is what Next Gen promises, so Nadal on the far side of the
        # net does not move it to GOAT Moments.
        (["alcaraz", "nadal"], YouTubePlaylist.NEXT_GEN),
        (["djokovic", "sinner"], YouTubePlaylist.NEXT_GEN),
        (["rune"], YouTubePlaylist.NEXT_GEN),
        (["federer", "nadal"], YouTubePlaylist.GOAT_MOMENTS),
        (["djokovic"], YouTubePlaylist.GOAT_MOMENTS),
        # Neither roster: left unfiled rather than forced somewhere it not belong.
        (["medvedev", "zverev"], None),
        ([], None),
    ],
)
def test_playlist_files_by_the_newest_generation_on_court(
    players: list[str],
    expected: YouTubePlaylist | None,
) -> None:
    assert pipeline_graph._playlist_for_players(players) is expected


def test_youtube_caption_is_cut_to_two_lines() -> None:
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz ends the Nadal era",
        caption=(
            "Alcaraz beats Nadal in Madrid. One year after losing to him. "
            "A third sentence that would push the credit below the fold."
        ),
    )

    shaped = pipeline_graph._shape_caption_for_platform(metadata, youtube=True)

    assert shaped.caption == (
        "Alcaraz beats Nadal in Madrid.\n"
        "One year after losing to him. A third sentence that would push the "
        "credit below the fold."
    )


def test_tiktok_caption_collapses_to_a_single_line() -> None:
    """Debate questions are replaced by the grounded title statement."""

    metadata = OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Alcaraz ends the Nadal era",
        caption="Timing or movement?\nWhich one won this point for Alcaraz?",
    )

    shaped = pipeline_graph._shape_caption_for_platform(metadata, youtube=False)

    assert shaped.caption == "Alcaraz ends the Nadal era."


def test_tiktok_caption_over_the_line_falls_back_to_its_first_sentence() -> None:
    metadata = OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Alcaraz ends the Nadal era",
        caption=(
            "Timing or movement?\n"
            "Which one won this point, and does it change how you rank the "
            "best returners on clay this season, or is that a separate debate "
            "that deserves its own video and its own comment section entirely?"
        ),
    )

    shaped = pipeline_graph._shape_caption_for_platform(metadata, youtube=False)

    assert shaped.caption == "Alcaraz ends the Nadal era."


def test_youtube_metadata_shape_enforces_title_and_caption_contract() -> None:
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz return? 😮 🔥",
        caption="Who wins this point?",
    )

    shaped = pipeline_graph._shape_caption_for_platform(metadata, youtube=True)

    title_words = shaped.title.removesuffix(" 🔥").split()
    assert 4 <= len(title_words) <= 5
    assert shaped.title.endswith(" 🔥")
    assert "?" not in shaped.title
    assert shaped.title.count("🔥") == 1
    assert len(shaped.caption.splitlines()) == 2
    assert "?" not in shaped.caption


def test_youtube_title_keeps_four_words_at_the_character_limit() -> None:
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="x" * 100,
        caption="A complete tennis point.",
    )

    shaped = pipeline_graph._shape_caption_for_platform(metadata, youtube=True)

    assert len(shaped.title) <= 100
    assert len(shaped.title.removesuffix(" 🔥").split()) == 4


def test_tiktok_caption_without_a_sentence_break_is_clipped_on_a_word() -> None:
    metadata = OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Alcaraz ends the Nadal era",
        caption="alcaraz " * 40,
    )

    shaped = pipeline_graph._shape_caption_for_platform(metadata, youtube=False)

    assert len(shaped.caption) <= pipeline_graph.TIKTOK_CAPTION_LINE_MAX_LENGTH
    assert shaped.caption.endswith("alcaraz")


@pytest.mark.asyncio
async def test_optimizer_rejects_unsupported_player_and_event_names(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    class HallucinatingStructuredLlm:
        async def ainvoke(self, _prompt: object) -> OptimizedMetadata:
            return OptimizedMetadata(
                platform=Platform.TIKTOK,
                title="AlCazar versus Nadal",
                caption="Who wins this ATP Finals point, AlCazar or Nadal?",
                hashtags=["#tennis", "#Nadal", "#ATPFinals"],
            )

    monkeypatch.setattr(
        pipeline_graph,
        "create_structured_llm",
        lambda *_args, **_kwargs: HallucinatingStructuredLlm(),
    )
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(
            mock_mode=True,
            mock_optimizer=False,
            llm_provider="ollama",
            audit_enabled=False,
            audit_runs_dir=tmp_path,
            _env_file=None,
        ),
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        scouted_videos=[creative_brief.source],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-grounding-fallback",
            output_path="runs/render-grounding-fallback/video.mp4",
            content_sha256="d" * 64,
        ),
    )

    update = await pipeline_graph.optimize_node(state)

    metadata = OptimizedMetadata.model_validate(update["optimized_metadata"]["tiktok"])
    assert metadata.title == creative_brief.hook_text
    # The fallback is what actually ships whenever grounding fails, so it has to
    # carry real reach metadata - not the single "#tennis" it used to emit while
    # discarding the players named in the source's own caption.
    assert "#Alcaraz" in metadata.hashtags
    assert "#tennis" in metadata.hashtags
    assert len(metadata.tags) >= 5
    # Grounding still governs: nothing may name a player the source never did.
    joined = " ".join([metadata.title, metadata.caption, *metadata.tags, *metadata.hashtags]).casefold()
    assert "medvedev" not in joined
    assert "source-derived metadata" in update["logs"][-1]


@pytest.mark.asyncio
async def test_optimizer_retries_one_ungrounded_answer_before_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    prompts: list[object] = []

    class CorrectingStructuredLlm:
        async def ainvoke(self, prompt: object) -> OptimizedMetadata:
            prompts.append(prompt)
            if len(prompts) == 1:
                return OptimizedMetadata(
                    platform=Platform.TIKTOK,
                    title="Nadal wins the final",
                    caption="Nadal wins this point.",
                    hashtags=["#Nadal"],
                )
            return OptimizedMetadata(
                platform=Platform.TIKTOK,
                title=creative_brief.hook_text,
                caption="Alcaraz plays the full point.",
                hashtags=["#Alcaraz", "#tennis"],
            )

    monkeypatch.setattr(
        pipeline_graph,
        "create_structured_llm",
        lambda *_args, **_kwargs: CorrectingStructuredLlm(),
    )
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(
            mock_mode=True,
            mock_optimizer=False,
            llm_provider="ollama",
            audit_enabled=False,
            audit_runs_dir=tmp_path,
            _env_file=None,
        ),
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        scouted_videos=[creative_brief.source],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-grounding-retry",
            output_path="runs/render-grounding-retry/video.mp4",
            content_sha256="f" * 64,
        ),
    )

    update = await pipeline_graph.optimize_node(state)
    metadata = OptimizedMetadata.model_validate(
        update["optimized_metadata"]["tiktok"]
    )

    assert len(prompts) == 2
    correction = str(prompts[1])
    assert "unsupported_entity:nadal" in correction
    assert "unsupported_outcome:wins" in correction
    assert metadata.title == creative_brief.hook_text
    assert "source-derived metadata" not in update["logs"][-1]


@pytest.mark.asyncio
async def test_optimizer_binds_model_platform_without_retrying(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    prompts: list[object] = []

    class WrongPlatformStructuredLlm:
        async def ainvoke(self, prompt: object) -> OptimizedMetadata:
            prompts.append(prompt)
            return OptimizedMetadata(
                platform=Platform.TIKTOK,
                title="Alcaraz takes over this point 🔥",
                caption=(
                    "Alcaraz controls the rally.\n"
                    "The full point shows the change in timing."
                ),
                tags=["Alcaraz", "tennis rally"],
                hashtags=["#Alcaraz", "#tennis"],
            )

    monkeypatch.setattr(
        pipeline_graph,
        "create_structured_llm",
        lambda *_args, **_kwargs: WrongPlatformStructuredLlm(),
    )
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(
            mock_mode=True,
            mock_optimizer=False,
            llm_provider="ollama",
            audit_enabled=False,
            audit_runs_dir=tmp_path,
            _env_file=None,
        ),
    )
    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_i"],
        scouted_videos=[creative_brief.source],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-platform-binding",
            output_path="runs/render-platform-binding/video.mp4",
            content_sha256="9" * 64,
        ),
    )

    update = await pipeline_graph.optimize_node(state)
    metadata = OptimizedMetadata.model_validate(
        update["optimized_metadata"]["youtube_shorts"]
    )

    assert len(prompts) == 1
    assert metadata.platform == Platform.YOUTUBE_SHORTS
    assert "normalized local model metadata" in update["logs"][-1]


def test_optimizer_platform_rules_cover_search_metadata_limits(
    creative_brief: CreativeBrief,
) -> None:
    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_i"],
        active_brief=creative_brief,
    )
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz owns this point 🔥",
        caption="Alcaraz takes control.\nFull tennis point from start to finish.",
        tags=[f"tag-{index}" for index in range(11)],
        hashtags=["Alcaraz", "#tennis", "#edit", "#atp", "#viral", "#extra"],
    )

    failures = pipeline_graph._metadata_platform_rule_failures(metadata, state)

    assert "youtube_tag_count" in failures
    assert "youtube_hashtag_count" in failures
    assert "youtube_shorts_hashtag" in failures
    assert "hashtag_prefix" in failures


def test_optimizer_grounds_arbitrary_player_names_in_visible_labels(
    creative_brief: CreativeBrief,
) -> None:
    visual = SourceVisualAssessment(
        content_type="live_match",
        tennis_court_visible=True,
        active_point_visible=True,
        multiple_players_visible=True,
        shot_exchange_visible=True,
        point_payoff_visible=True,
        scoreboard_or_match_context_visible=True,
        large_obstructive_text=False,
        ranking_or_list_format=False,
        persistent_decorative_text=False,
        foreign_watermark_visible=False,
        video_quality_score=8,
        action_score=8,
        vertical_fit_score=8,
        viral_moment_score=9,
        summary="A visible doubles rally.",
    )
    source = creative_brief.source.model_copy(
        update={
            "raw_transcript": "The Funniest Duo in Tennis",
            "audio_id": "The Funniest Duo in Tennis",
            "media_analysis": SourceMediaAnalysis(
                duration_seconds=36,
                width=1080,
                height=1440,
                fps=60,
                has_audio=True,
                mean_motion_score=10,
                peak_motion_score=50,
                recommended_start_time=0,
                recommended_end_time=36,
                technical_quality_score=95,
                visible_player_names=["Kyrgios", "Djokovic"],
                visible_event_text="Brisbane",
                visual_assessment=visual,
            ),
        }
    )
    brief = creative_brief.model_copy(
        update={
            "source": source,
            "hook_text": "Djokovic vs Kyrgios rally",
        }
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_d"],
        scouted_videos=[source],
        active_brief=brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-visible-context",
            output_path="runs/render-visible-context/video.mp4",
            content_sha256="e" * 64,
        ),
    )
    valid = OptimizedMetadata(
        platform=Platform.TIKTOK,
        title="Djokovic and Kyrgios in Brisbane",
        caption="Which partner read the point better? #tennis",
        hashtags=["#tennis", "#Djokovic", "#Kyrgios", "#Brisbane"],
    )
    hallucinated = valid.model_copy(
        update={"title": "De Minaur and Kyrgios in Brisbane"}
    )
    outcome_hallucinated = valid.model_copy(
        update={"title": "Djokovic wins in Brisbane"}
    )
    action_hallucinated = valid.model_copy(
        update={"title": "Djokovic and Kyrgios battle for net in Brisbane"}
    )

    assert pipeline_graph._optimizer_metadata_is_grounded(valid, state)
    assert not pipeline_graph._optimizer_metadata_is_grounded(hallucinated, state)
    assert not pipeline_graph._optimizer_metadata_is_grounded(
        outcome_hallucinated,
        state,
    )
    assert not pipeline_graph._optimizer_metadata_is_grounded(
        action_hallucinated,
        state,
    )
    # The edition year needs no grounding of its own - it is not an entity the
    # check governs - so a read tournament is all "Brisbane 2026" ever needed.
    dated = valid.model_copy(update={"title": "Djokovic and Kyrgios in Brisbane 2026"})
    assert pipeline_graph._optimizer_metadata_is_grounded(dated, state)

    # A tournament the OCR can report must be one the grounding check knows;
    # these two lists are derived from one source so they cannot drift apart.
    toronto_source = source.model_copy(
        update={
            "media_analysis": source.media_analysis.model_copy(
                update={"visible_event_text": "Toronto"}
            )
        }
    )
    toronto_state = state.model_copy(
        update={"active_brief": brief.model_copy(update={"source": toronto_source})}
    )
    toronto = valid.model_copy(
        update={"title": "Djokovic and Kyrgios in Toronto", "hashtags": ["#tennis"]}
    )
    assert pipeline_graph._optimizer_metadata_is_grounded(toronto, toronto_state)
    assert not pipeline_graph._optimizer_metadata_is_grounded(toronto, state)

    # Vision-read names are grounded by definition, keep their own casing, and
    # must survive alongside the broader reach tags.
    fallback_hashtags = pipeline_graph._fallback_optimized_metadata(state).hashtags
    assert "#Kyrgios" in fallback_hashtags
    assert "#Djokovic" in fallback_hashtags
    assert "#tennis" in fallback_hashtags
    punctuated_brief = brief.model_copy(
        update={"hook_text": "Djokovic vs Kyrgios rally."}
    )
    punctuated_state = state.model_copy(update={"active_brief": punctuated_brief})
    assert "rally.." not in pipeline_graph._fallback_optimized_metadata(
        punctuated_state
    ).caption


@pytest.mark.asyncio
async def test_optimizer_falls_back_when_local_model_json_is_malformed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    class MalformedStructuredLlm:
        async def ainvoke(self, _prompt: object) -> object:
            raise OutputParserException("invalid JSON", llm_output="not-json")

    monkeypatch.setattr(
        pipeline_graph,
        "create_structured_llm",
        lambda *_args, **_kwargs: MalformedStructuredLlm(),
    )
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(
            mock_mode=True,
            mock_optimizer=False,
            llm_provider="ollama",
            audit_enabled=False,
            audit_runs_dir=tmp_path,
            _env_file=None,
        ),
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        scouted_videos=[creative_brief.source],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-optimizer-fallback",
            output_path="runs/render-optimizer-fallback/video.mp4",
            content_sha256="c" * 64,
        ),
    )

    update = await pipeline_graph.optimize_node(state)

    metadata = OptimizedMetadata.model_validate(update["optimized_metadata"]["tiktok"])
    assert metadata.title == creative_brief.hook_text
    assert "#Alcaraz" in metadata.hashtags
    assert "#tennis" in metadata.hashtags
    assert len(metadata.tags) >= 5
    assert "normalized local model metadata" in update["logs"][-1]


@pytest.mark.asyncio
async def test_optimizer_drops_promotional_tokens_from_local_model_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    raw_output = json.dumps(
        {
            "platform": "tiktok",
            "title": "Alcaraz return winner bit.ly/xyz",
            "caption": (
                "Alcaraz reads the return early. Follow @rivalhandle on "
                "www.rival.tv and mail promo@example-rival.net for more."
            ),
        }
    )

    class PromotionalStructuredLlm:
        async def ainvoke(self, _prompt: object) -> object:
            raise OutputParserException(
                "title contains a link",
                llm_output=raw_output,
            )

    monkeypatch.setattr(
        pipeline_graph,
        "create_structured_llm",
        lambda *_args, **_kwargs: PromotionalStructuredLlm(),
    )
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(
            mock_mode=True,
            mock_optimizer=False,
            llm_provider="ollama",
            audit_enabled=False,
            audit_runs_dir=tmp_path,
            _env_file=None,
        ),
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        scouted_videos=[creative_brief.source],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-optimizer-promo",
            output_path="runs/render-optimizer-promo/video.mp4",
            content_sha256="d" * 64,
        ),
    )

    update = await pipeline_graph.optimize_node(state)

    metadata = OptimizedMetadata.model_validate(update["optimized_metadata"]["tiktok"])
    assert metadata.title == "Alcaraz return winner"
    assert "@rivalhandle" not in metadata.caption
    assert "example-rival.tv" not in metadata.caption
    assert "promo@example-rival.net" not in metadata.caption
    assert "Alcaraz reads the return early." in metadata.caption


@pytest.mark.asyncio
async def test_publication_options_reject_unavailable_tiktok_privacy_level(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    """Preflight now blocks this before discovery; this stays the last gate."""

    class PublicOnlyTikTokPublisher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "PublicOnlyTikTokPublisher":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_creator_options(self) -> TikTokCreatorOptions:
            return TikTokCreatorOptions(
                creator_username="mock",
                creator_nickname="Mock TikTok Account",
                privacy_level_options=[TikTokPrivacyLevel.PUBLIC_TO_EVERYONE],
                comment_disabled=False,
                duet_disabled=False,
                stitch_disabled=False,
                max_video_post_duration_sec=600,
            )

    monkeypatch.setattr(pipeline_graph, "TikTokPublisher", PublicOnlyTikTokPublisher)
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(
            mock_mode=True,
            audit_enabled=False,
            audit_runs_dir=tmp_path,
            _env_file=None,
        ),
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        active_brief=creative_brief,
    )

    update = await pipeline_graph.publication_options_node(state)

    assert update["current_stage"] == PipelineStage.FAILED.value
    assert "tiktok_post_consent" not in update
    assert "privacy level is unavailable" in update["logs"][-1]


@pytest.mark.asyncio
async def test_render_stops_before_rendering_when_duration_exceeds_tiktok_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    class ShortLimitTikTokPublisher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "ShortLimitTikTokPublisher":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_creator_options(self) -> TikTokCreatorOptions:
            return TikTokCreatorOptions(
                creator_username="mock",
                creator_nickname="Mock TikTok Account",
                privacy_level_options=[TikTokPrivacyLevel.SELF_ONLY],
                comment_disabled=False,
                duet_disabled=False,
                stitch_disabled=False,
                max_video_post_duration_sec=15,
            )

    class UnusedVideoRenderService:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("render must not start for a rejected destination")

    monkeypatch.setattr(pipeline_graph, "TikTokPublisher", ShortLimitTikTokPublisher)
    monkeypatch.setattr(pipeline_graph, "VideoRenderService", UnusedVideoRenderService)
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(
            mock_mode=True,
            audit_enabled=False,
            audit_runs_dir=tmp_path,
            _env_file=None,
        ),
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        active_brief=creative_brief,
    )

    update = await pipeline_graph.render_node(state)

    assert update["current_stage"] == PipelineStage.FAILED.value
    assert "render_output" not in update
    assert "planned duration" in update["logs"][-1]


@pytest.mark.asyncio
async def test_render_records_source_mark_cleanup_for_the_approval_gate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    class InpaintingVideoRenderService:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "InpaintingVideoRenderService":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def render_video(
            self,
            brief: CreativeBrief,
            *,
            run_dir: object = None,
            destination_platform: Platform | None = None,
        ) -> RenderedAsset:
            return RenderedAsset(
                provider=RenderProvider.REMOTION,
                render_id="render-disclosure",
                output_path="runs/render-disclosure/video.mp4",
                content_sha256="e" * 64,
                processing_notes=[
                    "Applied rights-gated ProPainter inpainting to 1 bounded "
                    "source region(s)."
                ],
            )

    monkeypatch.setattr(
        pipeline_graph,
        "VideoRenderService",
        InpaintingVideoRenderService,
    )
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(
            mock_mode=True,
            audit_enabled=False,
            audit_runs_dir=tmp_path,
            render_output_dir=tmp_path / "renders",
            source_watermark_cleanup_accounts={"example_creator_i"},
            _env_file=None,
        ),
    )
    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_i"],
        scouted_videos=[creative_brief.source],
        active_brief=creative_brief,
    )

    update = await pipeline_graph.render_node(state)

    processing_notes = update["render_output"]["processing_notes"]
    assert "ProPainter inpainting" in processing_notes[0]
    # Disclosure reports what the renderer actually did, nothing more. Appending
    # a cleanup note because the account is merely allowlisted claimed an edit
    # on renders where the detector never ran, which reads to a reviewer as a cut.
    assert not any(
        "cleaned the configured center-bottom source mark" in note
        for note in processing_notes
    )

    summary = pipeline_graph._brief_summary(
        PipelineState.model_validate(
            {
                **state.model_dump(mode="json", exclude_computed_fields=True),
                **update,
            }
        )
    )
    assert "Processing applied:" in summary
    assert "ProPainter inpainting" in summary
    assert "cleaned the configured center-bottom source mark" not in summary


@pytest.mark.asyncio
async def test_graph_interrupts_and_resumes_with_mocks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    source_asset: SourceVideoAsset,
    creative_brief: CreativeBrief,
) -> None:
    """Verify YouTube source -> TikTok destination cross-posting."""

    class FakeScraperService:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraperService":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_videos(
            self,
            account: str,
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            assert account == "example_creator_i"
            assert platform == Platform.YOUTUBE_SHORTS
            return [source_asset]

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            assert accounts == ["example_creator_i"]
            assert platform == Platform.YOUTUBE_SHORTS
            return [source_asset]

    class FakeVideoRenderService:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeVideoRenderService":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def render_video(
            self,
            brief: CreativeBrief,
            *,
            run_dir: object = None,
            destination_platform: Platform | None = None,
        ) -> RenderedAsset:
            assert brief == creative_brief
            assert destination_platform == Platform.TIKTOK
            return RenderedAsset(
                provider=RenderProvider.REMOTION,
                render_id="render-1",
                output_path="runs/render-1/render-1.mp4",
                content_sha256="a" * 64,
            )

    class FakePublishingService:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakePublishingService":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def dispatch_to_platforms(
            self,
            asset: RenderedAsset,
            metadata: OptimizedMetadata,
            platforms: list[Platform],
            *,
            tiktok_creator_options: object = None,
                tiktok_post_consent: object = None,
                youtube_channel_identity: object = None,
                youtube_post_disclosure: object = None,
                is_first_post_for: object = None,
            revalidate_rights: object = None,
            before_external_side_effect: object = None,
        ) -> dict[Platform, PublicationResult]:
            assert asset.output_path == "runs/render-1/render-1.mp4"
            assert metadata.title == "Alcaraz return winner"
            assert platforms == [Platform.TIKTOK]
            assert tiktok_creator_options is not None
            assert tiktok_post_consent is not None
            assert youtube_channel_identity is None
            assert callable(before_external_side_effect)
            before_external_side_effect(Platform.TIKTOK)
            return {
                Platform.TIKTOK: PublicationResult(
                    platform=Platform.TIKTOK,
                    visibility="SELF_ONLY",
                    publication_id="publish-final",
                )
            }

    async def fake_run_strategist(state: PipelineState) -> dict:
        state = PipelineState.model_validate(state)
        assert state.scouted_videos == [source_asset]
        return {
            "active_brief": creative_brief.model_dump(
                mode="json",
                exclude_computed_fields=True,
            ),
            "current_stage": PipelineStage.STRATEGY.value,
            "logs": [*state.logs, "mock strategist generated brief"],
        }

    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraperService)
    monkeypatch.setattr(pipeline_graph, "VideoRenderService", FakeVideoRenderService)
    monkeypatch.setattr(pipeline_graph, "PublishingService", FakePublishingService)
    monkeypatch.setattr(pipeline_graph, "run_strategist", fake_run_strategist)
    settings = Settings(
        mock_mode=True,
        trend_intelligence_enabled=False,
        audit_runs_dir=tmp_path,
        publish_ledger_path=tmp_path / "ledger.sqlite",
        _env_file=None,
    )
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)
    # The graph stores this imported node directly, so patch its settings seam
    # too; otherwise the test reads the worktree's production .env.
    monkeypatch.setattr(trend_intelligence, "get_settings", lambda: settings)

    app = pipeline_graph.build_graph()
    config = {"configurable": {"thread_id": "mock-thread"}}
    initial_state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
    )

    interrupted = await app.ainvoke(initial_state.model_dump(mode="json"), config=config)
    assert "__interrupt__" in interrupted
    interrupt_payload = interrupted["__interrupt__"][0].value
    assert interrupt_payload["output_path"] == "runs/render-1/render-1.mp4"
    assert interrupt_payload["render_id"] == "render-1"
    assert interrupt_payload["content_sha256"] == "a" * 64
    assert len(interrupt_payload["approval_sha256"]) == 64
    assert interrupt_payload["source_platform"] == "youtube_shorts"
    assert interrupt_payload["destination_platform"] == "tiktok"
    assert "quality_context" not in interrupt_payload
    assert "Title: Alcaraz return winner" in interrupt_payload["brief_summary"]
    assert "TikTok account: Mock TikTok Account (@mock)" in interrupt_payload[
        "brief_summary"
    ]
    assert "Commercial content disclosure: no" in interrupt_payload["brief_summary"]

    resumed = await app.ainvoke(
        Command(
            resume={
                "approved": True,
                "content_sha256": "a" * 64,
                "approval_sha256": interrupt_payload["approval_sha256"],
            }
        ),
        config=config,
    )
    assert resumed["approval_status"] == ApprovalDecision.APPROVED
    assert resumed["current_stage"] == PipelineStage.PUBLISHED
    metadata_by_platform = resumed["optimized_metadata"]
    metadata = metadata_by_platform.get(Platform.TIKTOK) or metadata_by_platform.get(
        Platform.TIKTOK.value
    )
    assert metadata is not None
    title = metadata.title if isinstance(metadata, OptimizedMetadata) else metadata["title"]
    assert title == "Alcaraz return winner"
    assert resumed["published_urls"] == {}
    publication_results = resumed["publication_results"]
    publication_result = publication_results.get(Platform.TIKTOK) or publication_results.get(
        Platform.TIKTOK.value
    )
    assert publication_result is not None
    publication_id = (
        publication_result.publication_id
        if isinstance(publication_result, PublicationResult)
        else publication_result["publication_id"]
    )
    assert publication_id == "publish-final"


@pytest.mark.asyncio
async def test_graph_stops_cleanly_when_render_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    source_asset: SourceVideoAsset,
    creative_brief: CreativeBrief,
) -> None:
    """Render failures should not continue into optimizer or approval."""

    class FakeScraperService:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeScraperService":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_videos(
            self,
            account: str,
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return [source_asset]

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return [source_asset]

    class FailedVideoRenderService:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FailedVideoRenderService":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def render_video(
            self,
            brief: CreativeBrief,
            *,
            run_dir: object = None,
            destination_platform: Platform | None = None,
        ) -> RenderedAsset:
            return RenderedAsset(
                provider=RenderProvider.REMOTION,
                render_id="render-failed",
                error_message="render failed",
            )

    async def fake_run_strategist(state: PipelineState) -> dict:
        state = PipelineState.model_validate(state)
        return {
            "active_brief": creative_brief.model_dump(
                mode="json",
                exclude_computed_fields=True,
            ),
            "current_stage": PipelineStage.STRATEGY.value,
            "logs": [*state.logs, "mock strategist generated brief"],
        }

    monkeypatch.setattr(pipeline_graph, "ScraperService", FakeScraperService)
    monkeypatch.setattr(pipeline_graph, "VideoRenderService", FailedVideoRenderService)
    monkeypatch.setattr(pipeline_graph, "run_strategist", fake_run_strategist)
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(
            mock_mode=True,
            audit_runs_dir=tmp_path,
            publish_ledger_path=tmp_path / "ledger.sqlite",
            _env_file=None,
        ),
    )

    app = pipeline_graph.build_graph()
    result = await app.ainvoke(
        PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_i"],
        ).model_dump(mode="json"),
        config={"configurable": {"thread_id": "failed-render-thread"}},
    )

    assert "__interrupt__" not in result
    assert result["current_stage"] == PipelineStage.FAILED
    render_output = result["render_output"]
    error_message = (
        render_output.error_message
        if isinstance(render_output, RenderedAsset)
        else render_output["error_message"]
    )
    assert error_message == "render failed"


def test_approval_resume_requires_boolean_and_matching_digest() -> None:
    digest = "d" * 64
    approval_digest = "f" * 64
    assert pipeline_graph._approval_response_to_bool(
        {
            "approved": True,
            "content_sha256": digest,
            "approval_sha256": approval_digest,
        },
        expected_sha256=digest,
        expected_approval_sha256=approval_digest,
    ) is True

    with pytest.raises(ValueError, match="boolean"):
        pipeline_graph._approval_response_to_bool(
            {
                "approved": "false",
                "content_sha256": digest,
                "approval_sha256": approval_digest,
            },
            expected_sha256=digest,
            expected_approval_sha256=approval_digest,
        )
    with pytest.raises(ValueError, match="does not match"):
        pipeline_graph._approval_response_to_bool(
            {
                "approved": True,
                "content_sha256": "e" * 64,
                "approval_sha256": approval_digest,
            },
            expected_sha256=digest,
            expected_approval_sha256=approval_digest,
        )
    with pytest.raises(ValueError, match="post details"):
        pipeline_graph._approval_response_to_bool(
            {
                "approved": True,
                "content_sha256": digest,
                "approval_sha256": "0" * 64,
            },
            expected_sha256=digest,
            expected_approval_sha256=approval_digest,
        )


def test_approval_digest_covers_per_run_tiktok_consent() -> None:
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        optimized_metadata={
            Platform.TIKTOK: OptimizedMetadata(
                platform=Platform.TIKTOK,
                title="Alcaraz return winner",
                caption="Timing or movement?",
                hashtags=["#tennis"],
            )
        },
        tiktok_post_consent=TikTokPostConsent(
            confirmed=True,
            privacy_level="SELF_ONLY",
            allow_comment=True,
        ),
    )
    enabled_digest = pipeline_graph._approval_payload_sha256(state)
    disabled_state = state.model_copy(
        update={
            "tiktok_post_consent": state.tiktok_post_consent.model_copy(
                update={"allow_comment": False}
            )
        }
    )

    assert pipeline_graph._approval_payload_sha256(disabled_state) != enabled_digest


def test_approval_digest_covers_per_run_youtube_disclosure() -> None:
    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_i"],
        youtube_post_disclosure=YouTubePostDisclosure(
            contains_synthetic_media=False,
            reason="No generated media.",
        ),
    )
    original = pipeline_graph._approval_payload_sha256(state)
    changed = state.model_copy(
        update={
            "youtube_post_disclosure": YouTubePostDisclosure(
                contains_synthetic_media=True,
                reason="Replacement pixels were synthesized.",
            )
        }
    )

    assert pipeline_graph._approval_payload_sha256(changed) != original


@pytest.mark.asyncio
async def test_youtube_publication_options_disclose_repaired_pixels(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    class FakeYouTubePublisher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FakeYouTubePublisher":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_channel_identity(self) -> YouTubeChannelIdentity:
            return YouTubeChannelIdentity(
                channel_id="UC-test",
                channel_title="Test channel",
            )

    monkeypatch.setattr(pipeline_graph, "YouTubeShortsPublisher", FakeYouTubePublisher)
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(mock_mode=True, audit_enabled=False, _env_file=None),
    )
    source = SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account="creator",
        video_url="https://example.com/source",
        duration_seconds=40,
        view_count=100,
        comment_count=2,
        save_count=1,
        audio_id="audio",
        raw_transcript="A complete tennis rally ends with a passing shot.",
    )
    brief = CreativeBrief(
        source=source,
        hook_text="Watch the passing shot",
        clips=[VideoEditClip(start_time=0, end_time=30)],
    )
    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_i"],
        scouted_videos=[source],
        active_brief=brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-repaired",
            output_path="/tmp/render.mp4",
            content_sha256="a" * 64,
            source_mark_resolution="repaired",
        ),
        optimized_metadata={
            Platform.YOUTUBE_SHORTS: OptimizedMetadata(
                platform=Platform.YOUTUBE_SHORTS,
                title="Passing shot",
                caption="Watch the point develop.",
            )
        },
    )

    update = await pipeline_graph.publication_options_node(state)

    assert update["youtube_post_disclosure"]["contains_synthetic_media"] is True
    assert "replacement pixels" in update["youtube_post_disclosure"]["reason"]


@pytest.mark.asyncio
async def test_publication_options_failure_stops_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    class FailedTikTokPublisher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FailedTikTokPublisher":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_creator_options(self) -> object:
            raise RuntimeError("provider secret details")

    monkeypatch.setattr(pipeline_graph, "TikTokPublisher", FailedTikTokPublisher)
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(mock_mode=True, audit_runs_dir=tmp_path, _env_file=None),
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
    )

    update = await pipeline_graph.publication_options_node(state)

    assert update["current_stage"] == PipelineStage.FAILED.value
    assert "RuntimeError" in update["logs"][-1]
    assert "secret details" not in update["logs"][-1]


@pytest.mark.asyncio
async def test_publish_preflight_failure_does_not_poison_ledger(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    source_asset: SourceVideoAsset,
    creative_brief: CreativeBrief,
) -> None:
    class FailingBeforeUploadPublisher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "FailingBeforeUploadPublisher":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def dispatch_to_platforms(self, *args: object, **kwargs: object) -> object:
            assert callable(kwargs["before_external_side_effect"])
            raise ValueError("account validation failed before upload")

    settings = Settings(
        mock_mode=True,
        publish_ledger_path=tmp_path / "ledger.sqlite",
        audit_runs_dir=tmp_path,
        _env_file=None,
    )
    monkeypatch.setattr(pipeline_graph, "PublishingService", FailingBeforeUploadPublisher)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)
    state = PipelineState(
        current_stage=PipelineStage.APPROVED,
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        scouted_videos=[source_asset],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-preflight-failure",
            output_path="runs/render-preflight-failure.mp4",
            content_sha256="f" * 64,
        ),
        approval_status=ApprovalDecision.APPROVED,
        optimized_metadata={
            Platform.TIKTOK: OptimizedMetadata(
                platform=Platform.TIKTOK,
                title="Approved title",
                caption="Approved caption",
            )
        },
        tiktok_creator_options=TikTokCreatorOptions(
            creator_username="mock",
            creator_nickname="Mock",
            privacy_level_options=["SELF_ONLY"],
            comment_disabled=False,
            duet_disabled=False,
            stitch_disabled=False,
            max_video_post_duration_sec=600,
        ),
        tiktok_post_consent=TikTokPostConsent(
            confirmed=True,
            privacy_level="SELF_ONLY",
        ),
    )

    with pytest.raises(ValueError, match="before upload"):
        await pipeline_graph.publish_node(state)

    assert PublishLedger(settings=settings).record_for(
        "unknown",
        Platform.TIKTOK,
        "render-preflight-failure",
    ) is None


@pytest.mark.asyncio
async def test_publish_claim_binds_the_reviewed_approval_digest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    source_asset: SourceVideoAsset,
    creative_brief: CreativeBrief,
) -> None:
    """The ledger compares approval_sha256 on reopen, so the claim must set it."""

    class ClaimThenFailPublisher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "ClaimThenFailPublisher":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def dispatch_to_platforms(self, *args: object, **kwargs: object) -> object:
            kwargs["before_external_side_effect"](Platform.TIKTOK)
            raise ValueError("provider timed out after the claim")

    settings = Settings(
        mock_mode=True,
        publish_ledger_path=tmp_path / "ledger.sqlite",
        audit_runs_dir=tmp_path,
        _env_file=None,
    )
    monkeypatch.setattr(pipeline_graph, "PublishingService", ClaimThenFailPublisher)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)
    state = PipelineState(
        current_stage=PipelineStage.APPROVED,
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        scouted_videos=[source_asset],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-approval-digest",
            output_path="runs/render-approval-digest.mp4",
            content_sha256="a" * 64,
        ),
        approval_status=ApprovalDecision.APPROVED,
        optimized_metadata={
            Platform.TIKTOK: OptimizedMetadata(
                platform=Platform.TIKTOK,
                title="Approved title",
                caption="Approved caption",
            )
        },
        tiktok_creator_options=TikTokCreatorOptions(
            creator_username="mock",
            creator_nickname="Mock",
            privacy_level_options=["SELF_ONLY"],
            comment_disabled=False,
            duet_disabled=False,
            stitch_disabled=False,
            max_video_post_duration_sec=600,
        ),
        tiktok_post_consent=TikTokPostConsent(
            confirmed=True,
            privacy_level="SELF_ONLY",
        ),
    )

    with pytest.raises(ValueError, match="after the claim"):
        await pipeline_graph.publish_node(state)

    record = PublishLedger(settings=settings).record_for(
        "local",
        Platform.TIKTOK,
        "render-approval-digest",
    )
    assert record is not None
    assert record["approval_sha256"] == pipeline_graph._approval_payload_sha256(state)


def test_processing_disclosure_block_stays_within_the_approval_budget(
    creative_brief: CreativeBrief,
) -> None:
    """A chatty render must not push the details message past Telegram's limit."""

    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-chatty",
            output_path="runs/render-chatty.mp4",
            content_sha256="b" * 64,
            processing_notes=[f"{index} " + "n" * 400 for index in range(20)],
        ),
    )

    block = pipeline_graph._processing_notes_summary(state)

    assert block.startswith("\n\nProcessing applied:\n")
    assert len(block) <= pipeline_graph.PROCESSING_NOTES_SUMMARY_MAX_LENGTH + 80
    # Nothing is dropped silently: the count is named and the run log has them all.
    assert "further note(s) in the run log" in block
    assert block.splitlines()[3].startswith("- 0 nnn")


def test_short_processing_disclosures_are_shown_in_full(
    creative_brief: CreativeBrief,
) -> None:
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-normal",
            output_path="runs/render-normal.mp4",
            content_sha256="c" * 64,
            processing_notes=[
                "Applied rights-gated ProPainter inpainting to 1 bounded source region(s).",
                "ProPainter licence basis: reviewed-test-license.",
            ],
        ),
    )

    block = pipeline_graph._processing_notes_summary(state)

    assert "further note(s)" not in block
    assert "- Applied rights-gated ProPainter inpainting to 1 bounded source region(s)." in block
    assert "- ProPainter licence basis: reviewed-test-license." in block


def test_independent_repair_qa_is_shown_in_the_telegram_summary(
    creative_brief: CreativeBrief,
) -> None:
    qa = WatermarkRepairQA(
        profile="strict",
        regions_checked=1,
        frames_checked=1800,
        frames_repaired=301,
        frames_without_donor=0,
        max_subject_pixels=0,
        subject_pixels_limit=0,
        worst_guessed_share=0.0,
        guessed_share_limit=0.0,
        min_donor_depth=10,
        donor_depth_minimum=10,
        checks_passed=["subject", "containment", "coverage", "timing"],
        evidence_sha256="d" * 64,
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-qa",
            output_path="runs/render-qa.mp4",
            content_sha256="c" * 64,
            source_mark_resolution="repaired",
            watermark_repair_qa=qa,
        ),
    )

    summary = pipeline_graph._brief_summary(state)

    assert "Independent watermark-repair QA:" in summary
    assert "Moving-subject contact: 0px (limit 0px)" in summary
    assert "Invented fill: 0.000% (limit 0.000%)" in summary
    assert qa.evidence_sha256 in summary
    assert pipeline_graph._approval_payload_sha256(state) != (
        pipeline_graph._approval_payload_sha256(
            state.model_copy(
                update={
                    "render_output": state.render_output.model_copy(
                        update={"watermark_repair_qa": None}
                    )
                }
            )
        )
    )


def _attribution_settings(tmp_path, **updates) -> Settings:
    """Live-publisher settings whose rights ledger lives under tmp_path."""

    return Settings(
        mock_mode=True,
        audit_enabled=False,
        audit_runs_dir=tmp_path,
        publish_ledger_path=tmp_path / "publish.sqlite",
        rights_ledger_path=tmp_path / "rights.sqlite",
        _env_file=None,
    ).model_copy(update={"mock_publisher": False, **updates})


def _attribution_grant(**updates: object) -> RightsGrant:
    now = datetime.now(timezone.utc)
    values: dict[str, object] = {
        "source_account": "example_creator_i",
        "source_platform": Platform.YOUTUBE_SHORTS,
        "destination_platforms": frozenset({Platform.TIKTOK}),
        "licensor": "Test licensor",
        "evidence_reference": "test-rights-record",
        "valid_from": now - timedelta(days=1),
        "valid_until": now + timedelta(days=1),
        "territories": frozenset({"worldwide"}),
        "derivative_edits_allowed": True,
        "commercial_use_allowed": True,
        "audio_cleared": True,
        "graphics_cleared": True,
        "attribution_required": True,
        "attribution_text": "Clip via @example_creator_i",
    }
    values.update(updates)
    return RightsGrant(**values)


def _approved_tiktok_state(
    creative_brief: CreativeBrief,
    *,
    attribution: str | None = None,
) -> PipelineState:
    return PipelineState(
        current_stage=PipelineStage.APPROVED,
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        scouted_videos=[creative_brief.source],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-attribution",
            output_path="runs/render-attribution.mp4",
            content_sha256="d" * 64,
        ),
        approval_status=ApprovalDecision.APPROVED,
        optimized_metadata={
            Platform.TIKTOK: OptimizedMetadata(
                platform=Platform.TIKTOK,
                title="Approved title",
                caption="Approved caption",
                attribution=attribution,
            )
        },
        tiktok_creator_options=TikTokCreatorOptions(
            creator_username="mock",
            creator_nickname="Mock",
            privacy_level_options=["SELF_ONLY"],
            comment_disabled=False,
            duet_disabled=False,
            stitch_disabled=False,
            max_video_post_duration_sec=600,
        ),
        tiktok_post_consent=TikTokPostConsent(
            confirmed=True,
            privacy_level="SELF_ONLY",
        ),
    )


@pytest.mark.asyncio
async def test_optimizer_attaches_grant_attribution_before_approval(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    """The reviewer must see the credit line the publisher will insist on."""

    settings = _attribution_settings(tmp_path)
    RightsLedger(settings.rights_ledger_path).add(_attribution_grant())
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        scouted_videos=[creative_brief.source],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-attribution",
            output_path="runs/render-attribution.mp4",
            content_sha256="d" * 64,
        ),
    )

    update = await pipeline_graph.optimize_node(state)

    metadata = OptimizedMetadata.model_validate(update["optimized_metadata"]["tiktok"])
    assert metadata.attribution == "Clip via @example_creator_i"
    reviewed = state.model_copy(
        update={"optimized_metadata": {Platform.TIKTOK: metadata}}
    )
    assert "Attribution: Clip via @example_creator_i" in pipeline_graph._brief_summary(reviewed)


@pytest.mark.asyncio
async def test_optimizer_adds_no_attribution_without_the_grant_condition(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    settings = _attribution_settings(tmp_path)
    RightsLedger(settings.rights_ledger_path).add(
        _attribution_grant(attribution_required=False, attribution_text=None)
    )
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        scouted_videos=[creative_brief.source],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-attribution",
            output_path="runs/render-attribution.mp4",
            content_sha256="d" * 64,
        ),
    )

    update = await pipeline_graph.optimize_node(state)

    metadata = OptimizedMetadata.model_validate(update["optimized_metadata"]["tiktok"])
    assert metadata.attribution is None
    assert "Attribution:" not in pipeline_graph._metadata_summary(
        state.model_copy(update={"optimized_metadata": {Platform.TIKTOK: metadata}})
    )


def test_youtube_source_credit_is_derived_from_the_selected_source(tmp_path) -> None:
    source = SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account="@example_creator_c",
        video_url="https://www.tiktok.com/@example_creator_c/video/123456",
        source_id="123456",
        view_count=100_000,
        comment_count=100,
        save_count=50,
        audio_id="sound",
        raw_transcript="Alcaraz wins the rally.",
    )
    brief = CreativeBrief(
        source=source,
        hook_text="Alcaraz wins the rally",
        clips=[VideoEditClip(start_time=0, end_time=30)],
        fact_checks=[],
    )
    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_c"],
        scouted_videos=[source],
        active_brief=brief,
    )
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz wins the rally",
        caption="A complete point.",
    )

    credited = pipeline_graph._with_required_attribution(
        metadata,
        state,
        _attribution_settings(tmp_path),
    )

    assert credited.source_credit == "Source: @example_creator_c on TikTok"
    assert "TennisTV" not in credited.source_credit


@pytest.mark.asyncio
async def test_publish_fails_closed_when_required_attribution_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    settings = _attribution_settings(tmp_path)
    RightsLedger(settings.rights_ledger_path).add(_attribution_grant())

    class UnreachablePublisher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("publisher must not run without required attribution")

    monkeypatch.setattr(pipeline_graph, "PublishingService", UnreachablePublisher)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.publish_node(_approved_tiktok_state(creative_brief))

    assert update["current_stage"] == PipelineStage.FAILED.value
    assert "requires source attribution" in update["logs"][-1]


@pytest.mark.asyncio
async def test_publish_passes_the_approved_attribution_to_the_publisher(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    settings = _attribution_settings(tmp_path)
    RightsLedger(settings.rights_ledger_path).add(_attribution_grant())
    dispatched: list[str | None] = []

    class CapturingPublisher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "CapturingPublisher":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def dispatch_to_platforms(self, *args: object, **kwargs: object) -> object:
            kwargs["revalidate_rights"]()
            dispatched.append(kwargs["metadata"].attribution)
            raise ValueError("stopped after the attribution gate")

    monkeypatch.setattr(pipeline_graph, "PublishingService", CapturingPublisher)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)
    state = _approved_tiktok_state(creative_brief, attribution="Clip via @example_creator_i")

    with pytest.raises(ValueError, match="stopped after the attribution gate"):
        await pipeline_graph.publish_node(state)

    assert dispatched == ["Clip via @example_creator_i"]


@pytest.mark.asyncio
async def test_publish_revalidation_blocks_a_newly_attributed_grant(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    """A grant re-issued with an attribution condition must stop the upload."""

    settings = _attribution_settings(tmp_path)
    ledger = RightsLedger(settings.rights_ledger_path)
    ledger.add(_attribution_grant(attribution_required=False, attribution_text=None))

    class RightsChangingPublisher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "RightsChangingPublisher":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def dispatch_to_platforms(self, *args: object, **kwargs: object) -> object:
            ledger.add(
                _attribution_grant(
                    valid_until=datetime.now(timezone.utc) + timedelta(days=30)
                )
            )
            kwargs["revalidate_rights"]()
            raise AssertionError("revalidation must reject the missing attribution")

    monkeypatch.setattr(pipeline_graph, "PublishingService", RightsChangingPublisher)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    with pytest.raises(PermissionError, match="requires source attribution"):
        await pipeline_graph.publish_node(_approved_tiktok_state(creative_brief))



def _record_other_publisher(path: Path) -> None:
    from services.publisher_host import PublisherHostRecord, write_record

    write_record(
        path,
        PublisherHostRecord(
            status="active",
            host_id="f" * 32,
            hostname="old-laptop",
            recorded_at=datetime.now(timezone.utc),
        ),
    )


@pytest.mark.asyncio
async def test_publish_refuses_when_another_machine_is_the_recorded_publisher(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    settings = _attribution_settings(tmp_path)
    RightsLedger(settings.rights_ledger_path).add(_attribution_grant())
    _record_other_publisher(settings.publisher_host_record_path)

    class UnreachablePublisher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("publisher must not run on a second host")

    monkeypatch.setattr(pipeline_graph, "PublishingService", UnreachablePublisher)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.publish_node(_approved_tiktok_state(creative_brief))

    assert update["current_stage"] == PipelineStage.FAILED.value
    assert update["logs"][-1].startswith("Publish refused:")
    assert "old-laptop" in update["logs"][-1]


@pytest.mark.asyncio
async def test_publish_refuses_when_the_publisher_host_record_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    settings = _attribution_settings(tmp_path).model_copy(
        update={"publisher_host_record_path": tmp_path / "absent" / "host.json"}
    )
    RightsLedger(settings.rights_ledger_path).add(_attribution_grant())

    class UnreachablePublisher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("publisher must not run without a host record")

    monkeypatch.setattr(pipeline_graph, "PublishingService", UnreachablePublisher)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.publish_node(_approved_tiktok_state(creative_brief))

    assert update["current_stage"] == PipelineStage.FAILED.value
    assert "record is missing" in update["logs"][-1]
    assert not settings.publisher_host_record_path.exists()


@pytest.mark.asyncio
async def test_publish_host_override_is_explicit_and_audited(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    settings = _attribution_settings(tmp_path).model_copy(
        update={"publisher_host_guard_override": True}
    )
    RightsLedger(settings.rights_ledger_path).add(_attribution_grant())
    _record_other_publisher(settings.publisher_host_record_path)
    events: list[str] = []
    real_audit = pipeline_graph._audit_transition

    def recording_audit(event_type: str, *args: object, **kwargs: object) -> None:
        events.append(event_type)
        real_audit(event_type, *args, **kwargs)

    class StoppingPublisher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "StoppingPublisher":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def dispatch_to_platforms(self, *args: object, **kwargs: object) -> object:
            raise ValueError("stopped after the host guard")

    monkeypatch.setattr(pipeline_graph, "PublishingService", StoppingPublisher)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)
    monkeypatch.setattr(pipeline_graph, "_audit_transition", recording_audit)

    state = _approved_tiktok_state(creative_brief, attribution="Clip via @example_creator_i")

    with pytest.raises(ValueError, match="stopped after the host guard"):
        await pipeline_graph.publish_node(state)

    assert events.index("publisher_host_guard_overridden") < events.index(
        "publish_rights_verified"
    )


def test_analysis_budget_is_shared_across_source_accounts() -> None:
    """One account must not consume every analysis slot.

    Ordering ahead of the budget is engagement-first, so the account with the
    largest following takes all of it. When that account's uploads then fail a
    hard media gate the run finds nothing - and fails identically on every
    later cycle, because the ordering is stable.

    Measured in production: one primary supplied 50 of 85 candidates at
    297k-996k views against a second at 31k-56k, and every one of its uploads
    is 720x900 - below the 1280px long-edge floor. All four slots went to
    videos that could not pass while the viable account was never examined.
    """

    from graph import _interleave_by_source_account

    class _Video:
        def __init__(self, account: str, index: int) -> None:
            self.origin_account = account
            self.source_id = f"{account}-{index}"

    ranked = [_Video("big_account", i) for i in range(5)]
    ranked += [_Video("small_account", i) for i in range(3)]

    interleaved = _interleave_by_source_account(ranked)

    # The budget is 4; both accounts have to be represented inside it.
    assert {video.origin_account for video in interleaved[:4]} == {
        "big_account",
        "small_account",
    }
    # Nothing is dropped, and each account keeps its own quality ordering.
    assert len(interleaved) == len(ranked)
    assert [v.source_id for v in interleaved if v.origin_account == "big_account"] == [
        f"big_account-{i}" for i in range(5)
    ]


def test_interleaving_is_a_no_op_for_a_single_account() -> None:
    from graph import _interleave_by_source_account

    class _Video:
        def __init__(self, index: int) -> None:
            self.origin_account = "only_account"
            self.source_id = str(index)

    ranked = [_Video(i) for i in range(4)]

    assert [v.source_id for v in _interleave_by_source_account(ranked)] == [
        "0",
        "1",
        "2",
        "3",
    ]


@pytest.mark.asyncio
async def test_optimizer_prompt_states_which_names_are_allowed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    """The model has to be told the allow-list, not asked to infer it.

    Grounding discards any output naming a player or tournament the source never
    mentions, but the prompt only said "mention only what is present" without
    saying what that was. The model guessed, was discarded, and the thin fallback
    shipped instead - which is how a rivalry edit published with one tag.
    """

    captured: list[object] = []

    class _RecordingLlm:
        async def ainvoke(self, prompt: object) -> OptimizedMetadata:
            captured.append(prompt)
            return OptimizedMetadata(
                platform=Platform.TIKTOK,
                title=creative_brief.hook_text,
                caption="Grounded caption.",
                tags=["tennis"],
                hashtags=["#tennis"],
            )

    monkeypatch.setattr(
        pipeline_graph,
        "create_structured_llm",
        lambda *_args, **_kwargs: _RecordingLlm(),
    )
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(
            mock_mode=True,
            mock_optimizer=False,
            llm_provider="ollama",
            audit_enabled=False,
            audit_runs_dir=tmp_path,
            _env_file=None,
        ),
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        scouted_videos=[creative_brief.source],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-optimizer-allowlist",
            output_path="runs/render-optimizer-allowlist/video.mp4",
            content_sha256="e" * 64,
        ),
    )

    await pipeline_graph.optimize_node(state)

    assert captured, "the optimizer never invoked the model"
    human_turn = "".join(str(part) for part in captured[0])
    assert "HARD NAMING LIMITS" in human_turn
    assert "Player names you may use" in human_turn
    assert "Tournaments you may use" in human_turn
    # The brief's own source text names Alcaraz, so it must be offered.
    assert "alcaraz" in human_turn.casefold()


def test_the_hook_counts_as_grounding(creative_brief: CreativeBrief) -> None:
    """The prompt hands the model the hook and tells it to lead with that name.

    The checker did not read the hook, so the model was invited to use it and
    then discarded for doing so - its output was rejected on nearly every run
    while the fallback, which does read the hook, named the same players
    happily. Prompt and checker have to agree on what is grounded.
    """

    brief = creative_brief.model_copy(
        update={"hook_text": "Federer serves, Nadal returns"}
    )
    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_i"],
        scouted_videos=[brief.source],
        active_brief=brief,
    )
    named_from_hook = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Federer serves, Nadal returns",
        caption="Nadal vs Federer rally.",
        tags=["nadal", "federer", "tennis"],
        hashtags=["#nadal", "#federer", "#tennis"],
    )

    assert pipeline_graph._optimizer_metadata_is_grounded(named_from_hook, state)

    # A name in neither the hook nor the source is still rejected.
    invented = named_from_hook.model_copy(
        update={"title": "Kyrgios serves, Nadal returns"}
    )
    assert not pipeline_graph._optimizer_metadata_is_grounded(invented, state)


def test_reach_expansion_keeps_tags_few_and_name_shaped(
    creative_brief: CreativeBrief,
) -> None:
    """Tags are the passive search floor and the only field that catches typos.

    A live run used 92 characters of the 500 YouTube allows, on terms like
    "shot", "game" and "action" that match nothing anyone types - while the
    misspellings people actually search for were absent entirely.
    """

    brief = creative_brief.model_copy(
        update={"hook_text": "Alcaraz vs Sinner rally"}
    )
    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_i"],
        scouted_videos=[brief.source],
        active_brief=brief,
    )
    thin = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title="Alcaraz vs Sinner rally",
        caption="A rally.",
        tags=["tennis", "shot", "game", "action"],
        hashtags=["#tennis"],
    )

    expanded = pipeline_graph._expand_metadata_for_reach(thin, state)
    joined = ", ".join(expanded.tags)

    # Ten tags of player names and their misspellings, not 480 characters of
    # them. YouTube's help says tags "play a minimal role in your video's
    # discovery"; @example_creator_d publishes none at all and holds a 236k median.
    assert len(joined) <= 500
    assert len(expanded.tags) <= pipeline_graph.YOUTUBE_TAG_COUNT
    assert len(joined) <= pipeline_graph.YOUTUBE_TAG_FIELD_LIMIT
    lowered = [tag.casefold() for tag in expanded.tags]
    # Misspellings are the whole point of this field.
    assert "alcarez" in lowered
    assert "janick sinner" in lowered
    # Full names and the pairing, which carry the search intent.
    assert "carlos alcaraz" in lowered
    assert any("alcaraz" in tag and "sinner" in tag for tag in lowered)
    # Single generic words are dropped rather than diluting the field.
    assert "shot" not in lowered
    assert "game" not in lowered
    # The rivalry portmanteau is a real niche tag in this corner of the app.
    assert "#sincaraz" in expanded.hashtags
    assert "#shorts" in expanded.hashtags


def test_reach_expansion_invents_no_player(creative_brief: CreativeBrief) -> None:
    """Expansion obeys the same grounding rule as the model."""

    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_i"],
        scouted_videos=[creative_brief.source],
        active_brief=creative_brief,
    )
    metadata = OptimizedMetadata(
        platform=Platform.YOUTUBE_SHORTS,
        title=creative_brief.hook_text,
        caption="A rally.",
        tags=["tennis"],
        hashtags=["#tennis"],
    )

    expanded = pipeline_graph._expand_metadata_for_reach(metadata, state)
    joined = " ".join([*expanded.tags, *expanded.hashtags]).casefold()

    for absent in ("medvedev", "tsitsipas", "kyrgios", "wimbledon"):
        assert absent not in joined


def test_rejection_without_reported_timings_still_ends_the_run() -> None:
    """Only a watermark report reopens a rejection; plain dislike is terminal."""

    state = PipelineState(
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        approval_status=ApprovalDecision.REJECTED,
    )

    assert pipeline_graph._route_after_approval(state) == "end"


def test_reviewer_intervals_override_the_cleanup_account_gate(tmp_path) -> None:
    """A person who watched the cut outranks an account allowlist."""

    from services.renderer import VideoRenderService

    settings = Settings(
        mock_mode=True,
        source_watermark_cleanup_accounts=set(),
        render_output_dir=tmp_path,
        _env_file=None,
    )
    service = VideoRenderService(settings=settings)
    try:
        brief = _brief_for_watermark_test()
        # Not in the allowlist, so nothing would be cleaned without a report.
        assert service._should_clean_source_watermark(brief) is False
        assert service._watermark_cleanup_intervals(brief) == ()

        service._reviewer_watermark_intervals = ((5.0, 8.0),)
        assert service._should_clean_source_watermark(brief) is True
        assert service._watermark_cleanup_intervals(brief) == ((5.0, 8.0),)
    finally:
        pass


def _brief_for_watermark_test() -> CreativeBrief:
    return CreativeBrief(
        source=SourceVideoAsset(
            platform=Platform.YOUTUBE_SHORTS,
            origin_account="somebody_new",
            video_url="https://cdn.example.com/source.mp4",
            view_count=100_000,
            comment_count=10,
            save_count=10,
            audio_id="sound-1",
            raw_transcript="Alcaraz rips a return winner.",
        ),
        hook_text="Alcaraz return winner",
        clips=[VideoEditClip(start_time=0, end_time=30, overlay_text=None)],
        fact_checks=[],
    )


@pytest.mark.asyncio
async def test_niche_movement_reaches_the_optimizer_below_the_platform_rules(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    """The digest's trend reading is advisory, and its position says so.

    It sits after the naming limits and before the platform title rules, so
    both still bind it. Order is the whole point: a model reading top-down
    meets the measured rules last, and last is what wins.
    """

    captured: list[object] = []

    class _RecordingLlm:
        async def ainvoke(self, prompt: object) -> OptimizedMetadata:
            captured.append(prompt)
            return OptimizedMetadata(
                platform=Platform.TIKTOK,
                title=creative_brief.hook_text,
                caption="Grounded caption.",
                tags=["tennis"],
                hashtags=["#tennis"],
            )

    monkeypatch.setattr(
        pipeline_graph,
        "create_structured_llm",
        lambda *_args, **_kwargs: _RecordingLlm(),
    )
    monkeypatch.setattr(
        pipeline_graph,
        "build_niche_trend_guidance",
        lambda *_args, **_kwargs: "MOVEMENT-BLOCK-SENTINEL",
    )
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(
            mock_mode=True,
            mock_optimizer=False,
            llm_provider="ollama",
            audit_enabled=False,
            audit_runs_dir=tmp_path,
            _env_file=None,
        ),
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        scouted_videos=[creative_brief.source],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-optimizer-movement",
            output_path="runs/render-optimizer-movement/video.mp4",
            content_sha256="f" * 64,
        ),
    )

    await pipeline_graph.optimize_node(state)

    assert captured, "the optimizer never invoked the model"
    human_turn = "".join(str(part) for part in captured[0])
    assert "MOVEMENT-BLOCK-SENTINEL" in human_turn
    assert human_turn.index("HARD NAMING LIMITS") < human_turn.index(
        "MOVEMENT-BLOCK-SENTINEL"
    )
    assert human_turn.index("MOVEMENT-BLOCK-SENTINEL") < human_turn.index(
        "YouTube Shorts rules"
    )


@pytest.mark.asyncio
async def test_a_silent_trend_reading_leaves_the_optimizer_prompt_unchanged(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    creative_brief: CreativeBrief,
) -> None:
    """An empty ledger must add no stray separator to the prompt."""

    captured: list[object] = []

    class _RecordingLlm:
        async def ainvoke(self, prompt: object) -> OptimizedMetadata:
            captured.append(prompt)
            return OptimizedMetadata(
                platform=Platform.TIKTOK,
                title=creative_brief.hook_text,
                caption="Grounded caption.",
                tags=["tennis"],
                hashtags=["#tennis"],
            )

    monkeypatch.setattr(
        pipeline_graph,
        "create_structured_llm",
        lambda *_args, **_kwargs: _RecordingLlm(),
    )
    monkeypatch.setattr(
        pipeline_graph,
        "build_niche_trend_guidance",
        lambda *_args, **_kwargs: "",
    )
    monkeypatch.setattr(
        pipeline_graph,
        "get_settings",
        lambda: Settings(
            mock_mode=True,
            mock_optimizer=False,
            llm_provider="ollama",
            audit_enabled=False,
            audit_runs_dir=tmp_path,
            _env_file=None,
        ),
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
        scouted_videos=[creative_brief.source],
        active_brief=creative_brief,
        render_output=RenderedAsset(
            provider=RenderProvider.REMOTION,
            render_id="render-optimizer-no-movement",
            output_path="runs/render-optimizer-no-movement/video.mp4",
            content_sha256="a" * 64,
        ),
    )

    await pipeline_graph.optimize_node(state)

    human_turn = "".join(str(part) for part in captured[0])
    assert "Recurring phrases" in human_turn or "No external trend profile" in human_turn
    assert "\n\n\n" not in human_turn


def _scout_failed_payloads(settings: Settings) -> list[dict]:
    """Read the scout_failed audit payloads a node run just wrote."""

    events_path = AuditService(settings=settings).runs_dir / "local" / "events.jsonl"
    events = [
        json.loads(line)
        for line in events_path.read_text(encoding="utf-8").splitlines()
    ]
    return [
        event["payload"]
        for event in events
        if event["event_type"] == "scout_failed"
    ]


@pytest.mark.asyncio
async def test_scout_discovery_failure_audit_names_class_and_message(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """scout_failed must carry a diagnostic payload, not {}.

    13 of 25 runs died at discovery with an empty payload
    (docs/SESSION_HANDOFF_2026-08-24.md section 5), so the audit trail could
    not say whether the scraper broke or the pool was merely barren. The
    message may embed provider URLs, so it is redacted before it is stored.
    """

    class ExplodingScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "ExplodingScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            raise RuntimeError(
                "Unable to extract universal data for rehydration from "
                "https://www.tiktok.com/@missingprofile/video/1?tok=abc123"
            )

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "source_analysis_enabled": False,
            "youtube_search_fallback_enabled": False,
            "audit_enabled": True,
        }
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", ExplodingScraper)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
            target_accounts=["missingprofile"],
        )
    )

    assert update["current_stage"] == PipelineStage.FAILED.value
    payloads = _scout_failed_payloads(settings)
    assert len(payloads) == 1
    payload = payloads[0]
    assert payload["failure_class"] == "RuntimeError"
    assert "Unable to extract universal data" in payload["failure_message"]
    assert "tok=abc123" not in payload["failure_message"]


@pytest.mark.asyncio
async def test_scout_no_candidates_audit_reports_the_funnel(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """A barren pool is the other scout_failed, and it has no exception.

    Its payload names the outcome and the funnel counts instead, plus the
    same identifier-free reason codes the discovery ledger bills runs to, so
    events.jsonl alone can say which gate emptied the pool.
    """

    class EmptyScraper:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "EmptyScraper":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_recent_profiles(
            self,
            accounts: list[str],
            platform: Platform,
        ) -> list[SourceVideoAsset]:
            return []

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={
            "source_analysis_enabled": False,
            "youtube_search_fallback_enabled": False,
            "audit_enabled": True,
        }
    )
    monkeypatch.setattr(pipeline_graph, "ScraperService", EmptyScraper)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.scout_node(
        PipelineState(
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
            target_accounts=["missingprofile"],
        )
    )

    assert update["current_stage"] == PipelineStage.FAILED.value
    payloads = _scout_failed_payloads(settings)
    assert len(payloads) == 1
    payload = payloads[0]
    assert payload["failure_class"] == "no_candidates"
    assert payload["failure_message"] == pipeline_graph.SCOUT_NO_CANDIDATES_LOG
    assert payload["source_pool"] == "profiles"
    assert payload["discovered_count"] == 0
    assert payload["metadata_qualified_count"] == 0
    assert payload["media_input_count"] == 0
    assert payload["reason_counts"] == {"no_sources_returned": 1}


def _preflight_failed_payloads(settings: Settings) -> list[dict]:
    events_path = AuditService(settings=settings).runs_dir / "local" / "events.jsonl"
    events = [
        json.loads(line)
        for line in events_path.read_text(encoding="utf-8").splitlines()
    ]
    return [
        event["payload"]
        for event in events
        if event["event_type"] == "preflight_failed"
    ]


@pytest.mark.asyncio
async def test_preflight_failure_audit_names_class_and_message(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    class ExplodingPreflight:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "ExplodingPreflight":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def validate(self, state: PipelineState) -> list[str]:
            raise ValueError(
                "required local Ollama model is not installed: qwen2.5:7b "
                "while calling Bearer sk-secret-token"
            )

    settings = _youtube_fallback_settings(tmp_path).model_copy(
        update={"audit_enabled": True, "preflight_enabled": True}
    )
    monkeypatch.setattr(pipeline_graph, "PreflightService", ExplodingPreflight)
    monkeypatch.setattr(pipeline_graph, "get_settings", lambda: settings)

    update = await pipeline_graph.preflight_node(
        PipelineState(
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
            target_accounts=["missingprofile"],
        )
    )

    assert update["current_stage"] == PipelineStage.FAILED.value
    payloads = _preflight_failed_payloads(settings)
    assert len(payloads) == 1
    payload = payloads[0]
    assert payload["failure_class"] == "ValueError"
    assert "required local Ollama model is not installed" in payload["failure_message"]
    assert "sk-secret-token" not in payload["failure_message"]
