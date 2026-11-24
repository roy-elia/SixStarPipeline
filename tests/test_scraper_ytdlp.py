"""Hermetic tests for free, cache-first YouTube profile discovery."""

from __future__ import annotations

from datetime import date, datetime, timezone
import json
import re

import httpx
import pytest

from config import Settings
from models import Platform, SourceVideoAsset
from services.scraper import ScraperService
from services.tennis_calendar import TournamentContext


def _settings(tmp_path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "mock_mode": True,
        "mock_scraper": False,
        "scraper_provider": "apify",
        "youtube_discovery_provider": "yt_dlp",
        "youtube_apify_fallback_enabled": False,
        "youtube_local_max_items": 3,
        "scraper_cache_dir": tmp_path / "scraper-cache",
        "_env_file": None,
    }
    values.update(overrides)
    return Settings(**values)


def _asset(account: str, source_id: str) -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.YOUTUBE_SHORTS,
        origin_account=account,
        video_url=f"https://www.youtube.com/shorts/{source_id}",
        source_id=source_id,
        duration_seconds=36,
        view_count=250_000,
        like_count=8_000,
        comment_count=100,
        save_count=0,
        audio_id=source_id,
        raw_transcript="Alcaraz wins a long rally with a passing shot.",
    )


def test_ytdlp_command_is_bounded_and_constructs_its_own_channel_url(tmp_path) -> None:
    service = ScraperService(settings=_settings(tmp_path))

    command = service._ytdlp_youtube_discovery_command("@example_creator_b")

    assert command[1:3] == ["-m", "yt_dlp"]
    assert "--ignore-config" in command
    assert "--no-plugin-dirs" in command
    assert command[command.index("--playlist-end") + 1] == "3"
    assert command[-2:] == ["--", "https://www.youtube.com/@example_creator_b/shorts"]
    assert "formats" not in command[command.index("--print") + 1]


@pytest.mark.parametrize(
    "account",
    ["https://youtube.com/@example_creator_b", "example_creator_b/shorts", "name;whoami"],
)
def test_ytdlp_discovery_rejects_non_handle_input(tmp_path, account: str) -> None:
    service = ScraperService(settings=_settings(tmp_path))

    with pytest.raises(ValueError, match="plain ASCII channel handle"):
        service._ytdlp_youtube_discovery_command(account)


def test_ytdlp_output_keeps_only_safe_selected_metadata() -> None:
    valid = {
        "id": "abcDEF12345",
        "title": "Alcaraz and Sinner Aesthetic Point",
        "duration": 30,
        "view_count": 74_042,
        "like_count": 2_331,
        "comment_count": 23,
        "timestamp": 1_783_000_000,
        "width": 1440,
        "height": 1800,
        "formats": [{"url": "https://signed-media.example/secret"}],
    }
    malicious = {"id": "../../bad", "title": "bad"}
    output = (
        json.dumps(valid) + "\n" + "not-json\n" + json.dumps(malicious) + "\n"
    ).encode()

    items = ScraperService._parse_ytdlp_youtube_output(output, limit=3)

    assert items == [
        {
            "id": "abcDEF12345",
            "url": "https://www.youtube.com/shorts/abcDEF12345",
            "title": "Alcaraz and Sinner Aesthetic Point",
            "duration": 30,
            "viewCount": 74_042,
            "likeCount": 2_331,
            "commentCount": 23,
            "timestamp": 1_783_000_000,
            "width": 1440,
            "height": 1800,
            "origin_account": None,
        }
    ]
    assert "signed-media" not in json.dumps(items)


@pytest.mark.asyncio
async def test_local_youtube_discovery_reuses_private_ttl_cache(
    tmp_path,
    monkeypatch,
) -> None:
    calls = 0

    async def request(account: str) -> dict[str, object]:
        nonlocal calls
        calls += 1
        assert account == "example_creator_b"
        return {
            "items": [
                {
                    "id": "abcDEF12345",
                    "url": "https://www.youtube.com/shorts/abcDEF12345",
                    "title": "Alcaraz wins a long rally",
                    "duration": 36,
                    "viewCount": 250_000,
                    "likeCount": 8_000,
                    "commentCount": 100,
                    "timestamp": 1_783_000_000,
                }
            ]
        }

    def reject_http(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("local YouTube discovery must not call an HTTP API client")

    settings = _settings(tmp_path, scraper_cache_ttl_seconds=3600)
    client = httpx.AsyncClient(transport=httpx.MockTransport(reject_http))
    service = ScraperService(settings=settings, client=client)
    monkeypatch.setattr(service, "_request_ytdlp_youtube_videos", request)

    first = await service.fetch_recent_videos(
        "@example_creator_b",
        Platform.YOUTUBE_SHORTS,
    )
    second = await service.fetch_recent_videos(
        "example_creator_b",
        Platform.YOUTUBE_SHORTS,
    )
    await service.aclose()
    await client.aclose()

    assert calls == 1
    assert first == second
    assert first[0].source_id == "abcDEF12345"
    cache_files = list((tmp_path / "scraper-cache").glob("*.json"))
    assert len(cache_files) == 1
    assert cache_files[0].stat().st_mode & 0o077 == 0


@pytest.mark.asyncio
async def test_local_result_limit_is_independent_of_apify_limit(
    tmp_path,
    monkeypatch,
) -> None:
    settings = _settings(
        tmp_path,
        apify_max_items=1,
        youtube_local_max_items=3,
        scraper_cache_enabled=False,
    )
    service = ScraperService(settings=settings)

    async def request(_account: str) -> dict[str, object]:
        return {
            "items": [
                {
                    "id": f"video00000{index}",
                    "url": f"https://www.youtube.com/shorts/video00000{index}",
                    "title": "Alcaraz rally point",
                    "duration": 36,
                    "viewCount": 100_000 + index,
                }
                for index in range(3)
            ]
        }

    monkeypatch.setattr(service, "_request_ytdlp_youtube_videos", request)

    videos = await service.fetch_recent_videos(
        "example_creator_b",
        Platform.YOUTUBE_SHORTS,
    )
    await service.aclose()

    assert len(videos) == 3


@pytest.mark.asyncio
async def test_local_youtube_trend_search_is_metadata_only_and_bounded(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ScraperService(
        settings=_settings(
            tmp_path,
            scraper_cache_enabled=False,
            trend_intelligence_queries=(
                "tennis match point",
                "tennis hot shot",
            ),
            youtube_search_max_results_per_query=2,
            youtube_search_max_total_results=3,
        )
    )
    queries: list[str] = []

    async def search(query: str) -> dict[str, object]:
        queries.append(query)
        return {
            "items": [
                {
                    "id": f"trend-{len(queries)}",
                    "title": "Tennis point of the match #tennis",
                    "duration": 36,
                    "view_count": 900_000,
                    "url": f"https://www.youtube.com/shorts/trend-{len(queries)}",
                }
            ]
        }

    monkeypatch.setattr(service, "_request_ytdlp_youtube_search", search)

    videos = await service.search_youtube_trend_videos()
    await service.aclose()

    assert queries == ["tennis match point", "tennis hot shot"]
    assert len(videos) == 2
    assert all(video.platform == Platform.YOUTUBE_SHORTS for video in videos)
    assert all("youtube.com/shorts/" in str(video.video_url) for video in videos)


@pytest.mark.asyncio
async def test_profiles_use_local_results_without_apify(
    tmp_path,
    monkeypatch,
) -> None:
    service = ScraperService(settings=_settings(tmp_path, scraper_cache_enabled=False))

    async def local(account: str) -> list[SourceVideoAsset]:
        return [_asset(account, f"video-{account}")]

    async def forbidden_fallback(_accounts: list[str]) -> list[SourceVideoAsset]:
        raise AssertionError("Apify fallback must remain disabled")

    monkeypatch.setattr(service, "_fetch_local_youtube_cached", local)
    monkeypatch.setattr(service, "_fetch_apify_youtube_profiles_cached", forbidden_fallback)

    videos = await service.fetch_recent_profiles(
        ["example_creator_b", "example_creator_d"],
        Platform.YOUTUBE_SHORTS,
    )
    await service.aclose()

    assert [video.origin_account for video in videos] == ["example_creator_b", "example_creator_d"]


@pytest.mark.asyncio
async def test_explicit_apify_fallback_batches_only_missing_profiles(
    tmp_path,
    monkeypatch,
) -> None:
    settings = _settings(
        tmp_path,
        youtube_apify_fallback_enabled=True,
        scraper_api_key="test-key",
        scraper_cache_enabled=False,
    )
    service = ScraperService(settings=settings)
    captured: list[list[str]] = []

    async def local(account: str) -> list[SourceVideoAsset]:
        return [_asset(account, "local-good1")] if account == "example_creator_b" else []

    async def fallback(accounts: list[str]) -> list[SourceVideoAsset]:
        captured.append(accounts)
        return [_asset("example_creator_d", "fallback01")]

    monkeypatch.setattr(service, "_fetch_local_youtube_cached", local)
    monkeypatch.setattr(service, "_fetch_apify_youtube_profiles_cached", fallback)

    videos = await service.fetch_recent_profiles(
        ["example_creator_b", "example_creator_d"],
        Platform.YOUTUBE_SHORTS,
    )
    await service.aclose()

    assert captured == [["example_creator_d"]]
    assert [video.source_id for video in videos] == ["local-good1", "fallback01"]


def test_apify_fallback_requires_apify_provider(tmp_path) -> None:
    with pytest.raises(ValueError, match="requires SCRAPER_PROVIDER=apify"):
        _settings(
            tmp_path,
            scraper_provider="generic",
            youtube_apify_fallback_enabled=True,
        )


def test_youtube_search_command_sanitizes_query_and_bounds_results(tmp_path) -> None:
    service = ScraperService(
        settings=_settings(
            tmp_path,
            youtube_search_fallback_enabled=True,
            youtube_search_queries=["Carlos Alcaraz match point"],
            youtube_search_max_results_per_query=4,
            youtube_search_max_total_results=8,
            youtube_search_allowed_accounts={"tennistv"},
        )
    )

    command = service._ytdlp_youtube_search_command(
        "  Carlos   Alcaraz\tmatch point  "
    )

    assert command[1:3] == ["-m", "yt_dlp"]
    assert "--ignore-config" in command
    assert "--no-plugin-dirs" in command
    assert command[-2] == "--"
    search = re.fullmatch(r"ytsearch(?:date)?(\d+):(.+)", command[-1])
    assert search is not None
    assert int(search.group(1)) == 4
    assert search.group(2) == "Carlos Alcaraz match point"


def test_effective_youtube_query_includes_tournament_and_current_year(tmp_path) -> None:
    service = ScraperService(
        settings=_settings(
            tmp_path,
            youtube_search_fallback_enabled=True,
            youtube_search_queries=["Carlos Alcaraz match point"],
        )
    )
    context = service.youtube_search_tournament_context(on_date=date(2026, 7, 13))

    assert context is not None
    assert context.name == "Wimbledon"

    current_year = service._effective_youtube_search_query(
        "Carlos Alcaraz match point",
        on_date=date(2026, 7, 13),
        tournament_context=context,
    )
    fixed_year = service._effective_youtube_search_query(
        "Carlos Alcaraz match point 2025",
        on_date=date(2026, 7, 13),
        tournament_context=context,
    )

    assert current_year.endswith("Wimbledon 2026")
    assert fixed_year.endswith("2025 Wimbledon")
    assert "2026" not in fixed_year


def test_effective_youtube_query_keeps_context_within_safe_length(tmp_path) -> None:
    service = ScraperService(
        settings=_settings(
            tmp_path,
            youtube_search_fallback_enabled=True,
            youtube_search_queries=["Carlos Alcaraz match point"],
        )
    )
    context = service.youtube_search_tournament_context(on_date=date(2026, 7, 13))
    near_limit_query = "Carlos Alcaraz " + "rally " * 17

    assert context is not None
    effective = service._effective_youtube_search_query(
        near_limit_query,
        on_date=date(2026, 7, 13),
        tournament_context=context,
    )

    assert "Wimbledon" in effective
    assert "2026" in effective
    assert 3 <= len(effective) <= 120
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 &'.,+\-]{2,119}", effective)


@pytest.mark.parametrize(
    "query",
    [
        "",
        "x" * 121,
        "Alcaraz rally\n--exec=bad",
        "Alcaraz rally; whoami",
        "https://youtube.com/results?search_query=alcaraz",
    ],
)
def test_youtube_search_command_rejects_untrusted_queries(
    tmp_path,
    query: str,
) -> None:
    service = ScraperService(
        settings=_settings(
            tmp_path,
            youtube_search_fallback_enabled=True,
            youtube_search_queries=["Carlos Alcaraz rally"],
            youtube_search_max_results_per_query=3,
            youtube_search_max_total_results=6,
            youtube_search_allowed_accounts={"tennistv"},
        )
    )

    with pytest.raises(ValueError, match="query"):
        service._ytdlp_youtube_search_command(query)


@pytest.mark.asyncio
async def test_youtube_search_fallback_is_local_bounded_and_deduplicated(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(
        tmp_path,
        scraper_provider="apify",
        scraper_cache_enabled=False,
        youtube_apify_fallback_enabled=False,
        youtube_search_fallback_enabled=True,
        youtube_search_queries=[
            "Carlos Alcaraz match point",
            "Carlos Alcaraz rally winner",
            "Carlos Alcaraz passing shot",
        ],
        youtube_search_max_results_per_query=2,
        youtube_search_max_total_results=3,
        youtube_search_allowed_accounts={"tennistv", "atptour"},
    )
    service = ScraperService(settings=settings)
    commands: list[list[str]] = []
    shared = {
        "id": "shared001",
        "title": "Alcaraz saves match point with an unreal rally winner",
        "duration": 36,
        "view_count": 900_000,
        "like_count": 40_000,
        "comment_count": 900,
        "uploader": "Tennis TV",
        "uploader_id": "@tennistv",
    }
    blocked = {
        "id": "blocked03",
        "title": "Reposted Alcaraz point",
        "duration": 32,
        "view_count": 2_000_000,
        "uploader": "Unapproved Reposts",
        "uploader_id": "@unapproved",
    }
    unique = {
        "id": "unique002",
        "title": "Alcaraz passing shot wins a long rally",
        "duration": 34,
        "view_count": 700_000,
        "like_count": 30_000,
        "comment_count": 600,
        "uploader": "ATP Tour",
        "uploader_id": "@atptour",
    }
    third = {
        "id": "third0003",
        "title": "Alcaraz forehand winner on match point",
        "duration": 38,
        "view_count": 650_000,
        "uploader": "Tennis TV",
        "uploader_id": "@tennistv",
    }
    beyond_total_limit = {
        "id": "fourth004",
        "title": "Alcaraz return winner in a long point",
        "duration": 35,
        "view_count": 600_000,
        "uploader": "ATP Tour",
        "uploader_id": "@atptour",
    }

    def output(*items: dict[str, object]) -> bytes:
        return b"\n".join(json.dumps(item).encode() for item in items)

    outputs = [
        output(shared, blocked),
        output(shared, unique),
        output(third, beyond_total_limit),
    ]

    class FakeProcess:
        def __init__(self, stdout: bytes) -> None:
            self.returncode = 0
            self.stdout = stdout

    async def fake_spawn(command: list[str], **_kwargs: object) -> FakeProcess:
        commands.append(command)
        return FakeProcess(outputs[len(commands) - 1])

    async def fake_communicate(
        _process: FakeProcess,
        **_kwargs: object,
    ) -> tuple[bytes, bytes]:
        return _process.stdout, b""

    async def forbidden_apify(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("YouTube search fallback must never use Apify")

    monkeypatch.setattr("services.scraper.spawn_process", fake_spawn)
    monkeypatch.setattr("services.scraper.communicate_with_cleanup", fake_communicate)
    monkeypatch.setattr(service, "_run_apify_actor", forbidden_apify)
    monkeypatch.setattr(
        service,
        "_fetch_apify_youtube_profiles_cached",
        forbidden_apify,
    )

    videos = await service.search_youtube_fallback_videos()
    await service.aclose()

    assert [video.source_id for video in videos] == [
        "shared001",
        "unique002",
        "third0003",
    ]
    assert len(videos) == settings.youtube_search_max_total_results
    assert len(commands) == len(settings.youtube_search_queries)
    for command in commands:
        search = re.fullmatch(r"ytsearch(?:date)?(\d+):(.+)", command[-1])
        assert search is not None
        assert int(search.group(1)) == settings.youtube_search_max_results_per_query
        assert ";" not in search.group(2)
        assert "\n" not in search.group(2)


@pytest.mark.asyncio
async def test_clean_source_substitution_is_local_official_and_metadata_matched(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(
        tmp_path,
        scraper_cache_enabled=False,
        youtube_clean_source_substitution_enabled=True,
        youtube_clean_replacement_allowed_accounts={"tennistv", "atptour"},
        youtube_search_max_results_per_query=4,
    )
    service = ScraperService(settings=settings)
    source = _asset("example_creator_d", "branded01").model_copy(
        update={
            "raw_transcript": (
                "Carlos Alcaraz saves match point with an unreal passing shot "
                "at Wimbledon"
            )
        }
    )
    queries: list[str] = []

    async def request(query: str) -> dict[str, object]:
        queries.append(query)
        return {
            "items": [
                {
                    "id": "official02",
                    "url": "https://www.youtube.com/shorts/official02",
                    "title": (
                        "Carlos Alcaraz saves match point with a passing shot at "
                        "Wimbledon"
                    ),
                    "duration": 36,
                    "viewCount": 800_000,
                    "origin_account": "atptour",
                },
                {
                    "id": "wrongplay3",
                    "url": "https://www.youtube.com/shorts/wrongplay3",
                    "title": "Jannik Sinner wins a point at Wimbledon",
                    "duration": 36,
                    "viewCount": 2_000_000,
                    "origin_account": "tennistv",
                },
                {
                    "id": "reposter04",
                    "url": "https://www.youtube.com/shorts/reposter04",
                    "title": source.raw_transcript,
                    "duration": 36,
                    "viewCount": 3_000_000,
                    "origin_account": "example_creator_b",
                },
            ]
        }

    async def forbidden_apify(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("clean-source substitution must never use Apify")

    monkeypatch.setattr(service, "_request_ytdlp_youtube_search", request)
    monkeypatch.setattr(service, "_run_apify_actor", forbidden_apify)

    videos = await service.search_clean_youtube_replacements(
        source,
        as_of=datetime(2026, 7, 14, tzinfo=timezone.utc),
    )
    await service.aclose()

    assert [video.source_id for video in videos] == ["official02"]
    assert [video.origin_account for video in videos] == ["atptour"]
    assert len(queries) == 1
    assert "alcaraz" in queries[0]
    assert "wimbledon" in queries[0]
    assert "2026" not in queries[0]
    assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 &'.,+\-]{2,119}", queries[0])


@pytest.mark.asyncio
async def test_clean_source_substitution_uses_bounded_official_context_query(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(
        tmp_path,
        scraper_cache_enabled=False,
        youtube_clean_source_substitution_enabled=True,
        youtube_same_moment_match_enabled=True,
        youtube_clean_replacement_allowed_accounts={"tennistv"},
        youtube_search_max_results_per_query=4,
    )
    service = ScraperService(settings=settings)
    source = _asset("example_creator_d", "branded46").model_copy(
        update={
            "raw_transcript": (
                "Jannik Sinner Canadian Open Toronto rally "
                "Sinner Aurafarming After 46-Shot Rally"
            )
        }
    )
    queries: list[str] = []

    async def request(query: str) -> dict[str, object]:
        queries.append(query)
        if query.startswith("sinner toronto"):
            return {
                "items": [
                    {
                        "id": "official46",
                        "url": "https://www.youtube.com/watch?v=official46",
                        "title": (
                            "Sinner Faces Paul | Toronto 2023 Highlights Semi-Finals"
                        ),
                        "duration": 764,
                        "viewCount": 435_000,
                        "origin_account": "tennistv",
                    }
                ]
            }
        return {
            "items": [
                {
                    "id": "wrongopen",
                    "url": "https://www.youtube.com/watch?v=wrongopen",
                    "title": "Jannik Sinner wins a rally at the Australian Open",
                    "duration": 45,
                    "viewCount": 2_000_000,
                    "origin_account": "tennistv",
                }
            ]
        }

    monkeypatch.setattr(service, "_request_ytdlp_youtube_search", request)

    videos = await service.search_clean_youtube_replacements(
        source,
        as_of=datetime(2026, 7, 14, tzinfo=timezone.utc),
    )
    await service.aclose()

    assert [video.source_id for video in videos] == ["official46"]
    assert len(queries) == 2
    assert queries[1].startswith("sinner toronto")
    assert "toronto" in queries[1]
    assert "46 shot" in queries[1]
    assert "rally" in queries[1]
    assert "match highlights" in queries[1]
    assert "2026" not in queries[1]


def test_clean_replacement_metadata_rejects_conflicting_tournament() -> None:
    source = _asset("example_creator_d", "branded-event").model_copy(
        update={
            "raw_transcript": (
                "Jannik Sinner 46 shot rally at the National Bank Open Toronto"
            )
        }
    )
    wrong_event = _asset("tennistv", "wrong-event").model_copy(
        update={
            "raw_transcript": "Jannik Sinner wins a rally at the Australian Open"
        }
    )
    same_event = _asset("tennistv", "same-event").model_copy(
        update={
            "raw_transcript": "Jannik Sinner Toronto 2023 highlights"
        }
    )

    assert ScraperService._replacement_metadata_similarity(source, wrong_event) == 0
    assert ScraperService._replacement_metadata_similarity(source, same_event) > 0


@pytest.mark.asyncio
async def test_clean_replacement_query_preserves_shot_count_and_drops_social_filler(
    tmp_path,
) -> None:
    service = ScraperService(
        settings=_settings(
            tmp_path,
            youtube_clean_source_substitution_enabled=True,
            youtube_clean_replacement_allowed_accounts={"tennistv"},
        )
    )
    source = _asset("example_creator_d", "branded-count").model_copy(
        update={
            "raw_transcript": (
                "Tommy Paul Jannik Sinner Canadian Open Toronto "
                "Aurafarming After 46-Shot Rally"
            )
        }
    )

    query = service._clean_youtube_replacement_query(
        source,
        as_of=datetime(2026, 7, 14, tzinfo=timezone.utc),
    )

    assert "46 shot rally" in query
    assert "aurafarming" not in query
    assert "2026" not in query
    await service.aclose()


@pytest.mark.asyncio
async def test_youtube_search_drops_missing_or_display_only_channel_identity(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(
        tmp_path,
        scraper_cache_enabled=False,
        youtube_search_fallback_enabled=True,
        youtube_search_queries=["Carlos Alcaraz rally"],
        youtube_search_max_results_per_query=3,
        youtube_search_max_total_results=3,
        youtube_search_allowed_accounts={"tennistv"},
    )
    service = ScraperService(settings=settings)
    output = b"\n".join(
        json.dumps(item).encode()
        for item in (
            {
                "id": "missing01",
                "title": "Alcaraz rally",
                "duration": 36,
                "channel": "Tennis TV",
            },
            {
                "id": "display02",
                "title": "Alcaraz point",
                "duration": 36,
                "uploader": "tennistv",
            },
            {
                "id": "trusted003",
                "title": "Alcaraz match point rally",
                "duration": 36,
                "uploader_id": "@tennistv",
            },
        )
    )

    class FakeProcess:
        returncode = 0

    async def fake_spawn(*_args: object, **_kwargs: object) -> FakeProcess:
        return FakeProcess()

    async def fake_communicate(
        _process: FakeProcess,
        **_kwargs: object,
    ) -> tuple[bytes, bytes]:
        return output, b""

    monkeypatch.setattr("services.scraper.spawn_process", fake_spawn)
    monkeypatch.setattr("services.scraper.communicate_with_cleanup", fake_communicate)

    videos = await service.search_youtube_fallback_videos()
    await service.aclose()

    assert [video.source_id for video in videos] == ["trusted003"]
    assert videos[0].origin_account == "tennistv"


@pytest.mark.asyncio
async def test_local_profile_failure_never_escalates_to_paid_apify(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ScraperService(
        settings=_settings(
            tmp_path,
            youtube_apify_fallback_enabled=True,
            scraper_api_key="test-key",
            scraper_cache_enabled=False,
        )
    )

    async def failed_local(_account: str) -> list[SourceVideoAsset]:
        raise TimeoutError("local extractor timed out")

    async def forbidden_apify(_accounts: list[str]) -> list[SourceVideoAsset]:
        raise AssertionError("local failures must never trigger paid fallback")

    monkeypatch.setattr(service, "_fetch_local_youtube_cached", failed_local)
    monkeypatch.setattr(service, "_fetch_apify_youtube_profiles_cached", forbidden_apify)

    with pytest.raises(RuntimeError, match="local YouTube profile discovery failed"):
        await service.fetch_recent_profiles(
            ["example_creator_b", "example_creator_d"],
            Platform.YOUTUBE_SHORTS,
        )
    await service.aclose()


@pytest.mark.asyncio
async def test_local_profile_extractor_failure_keeps_bounded_redacted_error(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ScraperService(
        settings=_settings(
            tmp_path,
            scraper_cache_enabled=False,
        )
    )

    class FailedProcess:
        returncode = 1

    async def fake_spawn(*_args: object, **_kwargs: object) -> FailedProcess:
        return FailedProcess()

    async def fake_communicate(
        _process: FailedProcess,
        **_kwargs: object,
    ) -> tuple[bytes, bytes]:
        return (
            b"",
            (b"x" * 400)
            + b" https://www.youtube.com/watch?v=private-id "
            + b"extractor rejected the request",
        )

    monkeypatch.setattr("services.scraper.spawn_process", fake_spawn)
    monkeypatch.setattr("services.scraper.communicate_with_cleanup", fake_communicate)

    with pytest.raises(RuntimeError) as error:
        await service._request_ytdlp_youtube_videos("example_creator_b")
    await service.aclose()

    message = str(error.value)
    assert message.startswith("local YouTube discovery failed: ")
    assert "https://www.youtube.com" not in message
    assert "[redacted-url]" in message
    assert len(message.rsplit(": ", 1)[-1]) <= 500


@pytest.mark.asyncio
async def test_composed_equivalent_queries_execute_once(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(
        tmp_path,
        scraper_cache_enabled=False,
        youtube_search_fallback_enabled=True,
        youtube_search_queries=[
            "Carlos Alcaraz rally",
            "Carlos   Alcaraz rally",
        ],
        youtube_search_tournament_context_enabled=False,
        youtube_search_append_current_year=False,
    )
    service = ScraperService(settings=settings)
    calls = 0

    async def request(_query: str) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {
            "items": [
                {
                    "id": "dedup001",
                    "url": "https://www.youtube.com/shorts/dedup001",
                    "title": "Alcaraz rally point",
                    "duration": 36,
                    "viewCount": 100_000,
                    "origin_account": "tennistv",
                }
            ]
        }

    monkeypatch.setattr(service, "_request_ytdlp_youtube_search", request)

    videos = await service.search_youtube_fallback_videos(
        as_of=datetime(2026, 7, 13, tzinfo=timezone.utc)
    )
    await service.aclose()

    assert calls == 1
    assert [video.source_id for video in videos] == ["dedup001"]


@pytest.mark.asyncio
async def test_empty_youtube_search_results_are_not_cached(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(
        tmp_path,
        scraper_cache_enabled=True,
        scraper_cache_ttl_seconds=3600,
        youtube_search_fallback_enabled=True,
        youtube_search_queries=["Carlos Alcaraz rally"],
        youtube_search_tournament_context_enabled=False,
        youtube_search_append_current_year=False,
    )
    service = ScraperService(settings=settings)
    calls = 0

    async def request(_query: str) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {"items": []}

    monkeypatch.setattr(service, "_request_ytdlp_youtube_search", request)
    as_of = datetime(2026, 7, 13, tzinfo=timezone.utc)

    assert await service.search_youtube_fallback_videos(as_of=as_of) == []
    assert await service.search_youtube_fallback_videos(as_of=as_of) == []
    await service.aclose()

    assert calls == 2
    assert list(settings.scraper_cache_dir.glob("*.json")) == []


@pytest.mark.asyncio
async def test_tournament_phase_partitions_search_cache(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(
        tmp_path,
        scraper_cache_enabled=True,
        scraper_cache_ttl_seconds=3600,
        youtube_search_fallback_enabled=True,
        youtube_search_queries=["Carlos Alcaraz rally"],
        youtube_search_append_current_year=False,
    )
    service = ScraperService(settings=settings)
    calls = 0

    async def request(_query: str) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {
            "items": [
                {
                    "id": "phase001",
                    "url": "https://www.youtube.com/shorts/phase001",
                    "title": "Alcaraz Wimbledon rally",
                    "duration": 36,
                    "viewCount": 100_000,
                    "origin_account": "wimbledon",
                }
            ]
        }

    monkeypatch.setattr(service, "_request_ytdlp_youtube_search", request)
    upcoming = TournamentContext(
        name="Wimbledon",
        year=2026,
        phase="upcoming",
        source="calendar",
        event_id="wimbledon-2026",
    )
    active = TournamentContext(
        name="Wimbledon",
        year=2026,
        phase="active",
        source="calendar",
        event_id="wimbledon-2026",
    )
    as_of = datetime(2026, 6, 29, tzinfo=timezone.utc)

    await service.search_youtube_fallback_videos(
        as_of=as_of,
        tournament_context=upcoming,
    )
    await service.search_youtube_fallback_videos(
        as_of=as_of,
        tournament_context=active,
    )
    await service.aclose()

    assert calls == 2
    assert len(list(settings.scraper_cache_dir.glob("*.json"))) == 2
