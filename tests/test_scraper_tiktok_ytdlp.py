"""Hermetic tests for free, profile-only TikTok discovery."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from config import Settings
from models import PipelineState, Platform, SourceVideoAsset
from services.preflight import PreflightService
from services.rights_ledger import RightsGrant, RightsLedger
from services.scraper import (
    ScraperService,
    TikTokProfileBlockedError,
    TikTokProfileDiscoveryError,
    TikTokProfileEmptyError,
    TikTokProfileRestrictedError,
)


def _settings(tmp_path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "mock_mode": True,
        "mock_scraper": False,
        "scraper_provider": "apify",
        "tiktok_discovery_provider": "yt_dlp",
        "tiktok_local_max_items": 3,
        "scraper_cache_dir": tmp_path / "scraper-cache",
        "_env_file": None,
    }
    values.update(overrides)
    return Settings(**values)


def _asset(account: str, source_id: str) -> SourceVideoAsset:
    return SourceVideoAsset(
        platform=Platform.TIKTOK,
        origin_account=account,
        video_url=f"https://www.tiktok.com/@{account}/video/{source_id}",
        source_id=source_id,
        duration_seconds=36,
        view_count=250_000,
        like_count=8_000,
        comment_count=100,
        save_count=0,
        audio_id=source_id,
        raw_transcript="Djokovic wins a long rally with a passing shot.",
    )


def test_tiktok_ytdlp_command_is_profile_only_and_bounded(tmp_path) -> None:
    service = ScraperService(settings=_settings(tmp_path))

    command = service._ytdlp_tiktok_discovery_command("@example_creator_e")

    assert command[1:3] == ["-m", "yt_dlp"]
    assert "--ignore-config" in command
    assert "--no-plugin-dirs" in command
    assert "--flat-playlist" in command
    assert command[command.index("--playlist-end") + 1] == "3"
    assert command[-2:] == ["--", "https://www.tiktok.com/@example_creator_e"]


@pytest.mark.parametrize(
    "account",
    ["https://tiktok.com/@example_creator_e", "name/video/123", "name;whoami"],
)
def test_tiktok_ytdlp_discovery_rejects_non_handle_input(
    tmp_path,
    account: str,
) -> None:
    service = ScraperService(settings=_settings(tmp_path))

    with pytest.raises(ValueError, match="plain ASCII account handle"):
        service._ytdlp_tiktok_discovery_command(account)


def test_tiktok_ytdlp_output_keeps_only_valid_profile_metadata() -> None:
    valid = {
        "id": "7000000000000000011",
        "title": "Djokovic tennis edit",
        "duration": 37,
        "view_count": 102_500,
        "like_count": 4_000,
        "comment_count": 90,
        "repost_count": 12,
        "timestamp": 1_784_302_225,
        "uploader": "example_creator_e",
        "formats": [{"url": "https://signed-media.example/secret"}],
    }
    wrong_account = {
        **valid,
        "id": "7000000000000000012",
        "uploader": "unlicensed_account",
    }
    malformed = {**valid, "id": "../../bad"}
    output = (
        json.dumps(valid)
        + "\n"
        + json.dumps(wrong_account)
        + "\n"
        + json.dumps(malformed)
        + "\n"
    ).encode()

    items = ScraperService._parse_ytdlp_tiktok_output(
        output,
        account="example_creator_e",
        limit=3,
    )

    assert items == [
        {
            "id": "7000000000000000011",
            "url": (
                "https://www.tiktok.com/@example_creator_e/video/"
                "7000000000000000011"
            ),
            "title": "Djokovic tennis edit",
            "duration": 37,
            "viewCount": 102_500,
            "likeCount": 4_000,
            "commentCount": 90,
            "shareCount": 12,
            "timestamp": 1_784_302_225,
            "width": None,
            "height": None,
            "origin_account": "example_creator_e",
        }
    ]
    assert "signed-media" not in json.dumps(items)


@pytest.mark.parametrize(
    ("provider_output", "expected_type", "reason_code"),
    [
        (
            b"ERROR: This account does not have any videos posted",
            TikTokProfileEmptyError,
            "profile_empty",
        ),
        (
            b"ERROR: The account is private or has embedding disabled",
            TikTokProfileRestrictedError,
            "profile_restricted",
        ),
        (
            # TikTok's bot check serves a page without user data, so this is a
            # host-level block, not a private profile.
            b"ERROR: Unable to extract secondary user ID",
            TikTokProfileBlockedError,
            "provider_blocked",
        ),
        (
            # TikTok's own private status (10222) on a page that had user data.
            b"ERROR: [TikTok:user] x: This user's account is private. Log into "
            b"an account that has access",
            TikTokProfileRestrictedError,
            "profile_restricted",
        ),
        (
            # Both lines appear together when warnings are not suppressed; the
            # block decides, because the warning is printed on every block.
            b"WARNING: This user's account is either private or has embedding "
            b"disabled\nERROR: Unable to extract secondary user ID",
            TikTokProfileBlockedError,
            "provider_blocked",
        ),
        (
            b"ERROR: Your IP address is blocked from accessing this post",
            TikTokProfileBlockedError,
            "provider_blocked",
        ),
        (
            b"ERROR: Unable to solve JS challenge",
            TikTokProfileBlockedError,
            "provider_blocked",
        ),
        (
            b"ERROR: TikTok is requiring login for access to this content",
            TikTokProfileBlockedError,
            "provider_blocked",
        ),
        (
            b"ERROR: Unable to download JSON metadata: HTTP Error 403: Forbidden",
            TikTokProfileBlockedError,
            "provider_blocked",
        ),
        (
            b"ERROR: HTTP Error 429: Too Many Requests",
            TikTokProfileBlockedError,
            "provider_blocked",
        ),
        (
            # A secUid listing that returns no posts. A blocked host gets this
            # for public accounts, so it must not bench the source for days.
            b"ERROR: This user's account is likely either private or all of "
            b"their videos are private. Log into an account that has access",
            TikTokProfileBlockedError,
            "provider_blocked",
        ),
        (
            b"ERROR: temporary extractor breakage at https://example.test/private",
            TikTokProfileDiscoveryError,
            "provider_unavailable",
        ),
    ],
)
def test_tiktok_profile_failures_map_to_safe_reason_codes(
    provider_output: bytes,
    expected_type: type[TikTokProfileDiscoveryError],
    reason_code: str,
) -> None:
    error = ScraperService._tiktok_profile_discovery_error(provider_output)

    assert type(error) is expected_type
    assert error.reason_code == reason_code
    assert "example.test" not in str(error)


@pytest.mark.asyncio
async def test_local_tiktok_discovery_reuses_private_ttl_cache(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def request(account: str) -> dict[str, object]:
        nonlocal calls
        calls += 1
        assert account == "example_creator_e"
        return {
            "items": [
                {
                    "id": "7000000000000000011",
                    "url": (
                        "https://www.tiktok.com/@example_creator_e/video/"
                        "7000000000000000011"
                    ),
                    "title": "Djokovic wins a long rally",
                    "duration": 36,
                    "viewCount": 250_000,
                    "likeCount": 8_000,
                    "commentCount": 100,
                    "timestamp": 1_784_302_225,
                    "origin_account": "example_creator_e",
                }
            ]
        }

    def reject_http(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("local TikTok discovery must not call a paid API")

    client = httpx.AsyncClient(transport=httpx.MockTransport(reject_http))
    service = ScraperService(settings=_settings(tmp_path), client=client)
    monkeypatch.setattr(service, "_request_ytdlp_tiktok_videos", request)

    first = await service.fetch_recent_videos(
        "@example_creator_e",
        Platform.TIKTOK,
    )
    second = await service.fetch_recent_videos(
        "example_creator_e",
        Platform.TIKTOK,
    )
    await service.aclose()
    await client.aclose()

    assert calls == 1
    assert first == second
    assert first[0].source_id == "7000000000000000011"
    cache_files = list((tmp_path / "scraper-cache").glob("*.json"))
    assert len(cache_files) == 1
    assert cache_files[0].stat().st_mode & 0o077 == 0


@pytest.mark.asyncio
async def test_local_tiktok_discovery_refreshes_its_short_cache(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def request(_account: str) -> dict[str, object]:
        nonlocal calls
        calls += 1
        source_id = str(7000000000000000011 + calls)
        return {
            "items": [
                {
                    "id": source_id,
                    "url": (
                        "https://www.tiktok.com/@example_creator_e/video/"
                        f"{source_id}"
                    ),
                    "title": "Fresh tennis point",
                    "duration": 36,
                    "viewCount": 250_000,
                    "commentCount": 100,
                    "origin_account": "example_creator_e",
                }
            ]
        }

    service = ScraperService(
        settings=_settings(tmp_path, tiktok_local_cache_ttl_seconds=60)
    )
    monkeypatch.setattr(service, "_request_ytdlp_tiktok_videos", request)

    first = await service.fetch_recent_videos("example_creator_e", Platform.TIKTOK)
    cache_path = next((tmp_path / "scraper-cache").glob("*.json"))
    payload = json.loads(cache_path.read_text(encoding="utf-8"))
    payload["created_at"] = 0
    cache_path.write_text(json.dumps(payload), encoding="utf-8")
    second = await service.fetch_recent_videos("example_creator_e", Platform.TIKTOK)
    await service.aclose()

    assert calls == 2
    assert first[0].source_id != second[0].source_id


@pytest.mark.asyncio
async def test_local_profile_batch_keeps_success_when_another_profile_fails(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ScraperService(settings=_settings(tmp_path))

    async def fetch(account: str) -> list[SourceVideoAsset]:
        if account == "missing":
            raise RuntimeError("profile unavailable")
        return [_asset(account, "7000000000000000011")]

    monkeypatch.setattr(service, "_fetch_local_tiktok_cached", fetch)

    videos = await service.fetch_recent_profiles(
        ["missing", "example_creator_e"],
        Platform.TIKTOK,
    )
    await service.aclose()

    assert [video.origin_account for video in videos] == ["example_creator_e"]


@pytest.mark.asyncio
async def test_local_profile_batch_recovers_one_transient_provider_failure(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ScraperService(settings=_settings(tmp_path))
    calls = 0

    async def fetch(account: str) -> list[SourceVideoAsset]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TikTokProfileDiscoveryError("provider unavailable")
        return [_asset(account, "7000000000000000011")]

    monkeypatch.setattr(service, "_fetch_local_tiktok_cached", fetch)

    videos = await service._fetch_local_tiktok_profiles(["example_creator_e"])
    await service.aclose()

    assert calls == 2
    assert [video.origin_account for video in videos] == ["example_creator_e"]


@pytest.mark.asyncio
async def test_tiktok_block_is_retried_by_scout_and_the_health_probe(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A block that clears on the next request must not cost the profile."""

    service = ScraperService(settings=_settings(tmp_path))
    calls: list[str] = []

    async def fetch(account: str) -> list[SourceVideoAsset]:
        calls.append(account)
        if len(calls) % 2 == 1:
            raise ScraperService._tiktok_profile_discovery_error(
                b"ERROR: [TikTok:user] example_creator_e: Unable to extract secondary "
                b"user ID. If you are able to get the channel_id"
            )
        return [_asset(account, "7000000000000000011")]

    monkeypatch.setattr(service, "_fetch_local_tiktok_cached", fetch)

    scout_videos = await service._fetch_local_tiktok_profiles(["example_creator_e"])
    probe_videos = await service.fetch_recent_videos("example_creator_e", Platform.TIKTOK)
    await service.aclose()

    assert calls == ["example_creator_e"] * 4
    assert [video.origin_account for video in scout_videos] == ["example_creator_e"]
    assert [video.origin_account for video in probe_videos] == ["example_creator_e"]


@pytest.mark.asyncio
async def test_local_profile_batch_does_not_retry_permanent_profile_state(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ScraperService(settings=_settings(tmp_path))
    calls = 0

    async def fetch(_account: str) -> list[SourceVideoAsset]:
        nonlocal calls
        calls += 1
        raise TikTokProfileRestrictedError("profile restricted")

    monkeypatch.setattr(service, "_fetch_local_tiktok_cached", fetch)

    with pytest.raises(TikTokProfileRestrictedError):
        await service._fetch_local_tiktok_profiles(["restricted"])
    await service.aclose()

    assert calls == 1


@pytest.mark.asyncio
async def test_local_tiktok_mode_never_falls_back_to_paid_search(tmp_path) -> None:
    service = ScraperService(settings=_settings(tmp_path))

    with pytest.raises(ValueError, match="paid search fallback is disabled"):
        await service.search_recent_videos(["tennis rally"], Platform.TIKTOK)
    await service.aclose()


def _paid_search_settings(tmp_path, **overrides: object) -> Settings:
    """Build live-publishing settings whose only discovery mode is paid search."""

    values: dict[str, object] = {
        "mock_mode": True,
        "mock_scraper": False,
        "mock_publisher": False,
        "mock_telegram": False,
        "mock_renderer": False,
        "telegram_allowed_user_ids": {1},
        "source_rights_confirmed": True,
        "approved_source_accounts": {"example_creator_e"},
        "publisher_allow_test_endpoints": True,
        "youtube_expected_channel_id": "UC0000000000000000000000",
        "scraper_provider": "apify",
        "tiktok_discovery_provider": "configured",
        "scraper_api_key": "apify-secret",
        "scraper_cache_enabled": False,
        "scraper_cache_dir": tmp_path / "scraper-cache",
        "rights_ledger_path": tmp_path / "private" / "rights.sqlite",
        "_env_file": None,
    }
    values.update(overrides)
    return Settings(**values)


def _tiktok_route_grant() -> RightsGrant:
    now = datetime.now(timezone.utc)
    return RightsGrant(
        source_account="@example_creator_e",
        source_platform=Platform.TIKTOK,
        destination_platforms=frozenset({Platform.YOUTUBE_SHORTS}),
        licensor="Authorized rights holder",
        evidence_reference="contract-v1 stored in password manager",
        valid_from=now - timedelta(days=1),
        valid_until=now + timedelta(days=30),
        territories=frozenset({"worldwide"}),
        derivative_edits_allowed=True,
        commercial_use_allowed=True,
        audio_cleared=True,
        graphics_cleared=True,
    )


@pytest.mark.asyncio
async def test_paid_search_is_refused_without_an_active_route_grant(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ScraperService(settings=_paid_search_settings(tmp_path))

    async def unreachable(**kwargs: object) -> list[dict[str, Any]]:
        raise AssertionError("the paid Actor must not be started")

    monkeypatch.setattr(service, "_run_apify_actor", unreachable)

    with pytest.raises(ValueError, match="paid search discovery is blocked"):
        await service.search_recent_videos(["tennis rally"], Platform.TIKTOK)
    await service.aclose()


@pytest.mark.asyncio
async def test_paid_search_proceeds_once_a_route_grant_is_active(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _paid_search_settings(tmp_path)
    RightsLedger(settings.rights_ledger_path).add(_tiktok_route_grant())
    service = ScraperService(settings=settings)

    async def run_actor(**kwargs: object) -> dict[str, Any]:
        return {
            "items": [
                {
                    "authorMeta": {"name": "licensed_tennis"},
                    "webVideoUrl": (
                        "https://www.tiktok.com/@licensed_tennis/video/123456"
                    ),
                    "duration": 38,
                    "playCount": 900_000,
                    "diggCount": 30_000,
                    "commentCount": 4_000,
                    "shareCount": 8_000,
                    "collectCount": 12_000,
                    "id": "123456",
                    "text": "Championship point with an impossible diving volley.",
                }
            ]
        }

    monkeypatch.setattr(service, "_run_apify_actor", run_actor)

    videos = await service.search_recent_videos(["tennis rally"], Platform.TIKTOK)
    await service.aclose()

    assert [video.source_id for video in videos] == ["123456"]


@pytest.mark.asyncio
async def test_paid_search_gate_is_inactive_while_publishing_is_mocked(tmp_path) -> None:
    settings = _paid_search_settings(
        tmp_path,
        mock_publisher=True,
        mock_telegram=True,
        mock_renderer=True,
    )
    service = ScraperService(settings=settings)

    service._require_publishable_search_route(Platform.TIKTOK)
    await service.aclose()

    assert not settings.rights_ledger_path.exists()


@pytest.mark.asyncio
async def test_local_tiktok_preflight_needs_no_scraper_api_key(tmp_path) -> None:
    settings = _settings(
        tmp_path,
        scraper_api_key=None,
        approved_source_accounts={"example_creator_e"},
        rights_ledger_path=tmp_path / "private" / "rights.sqlite",
        # Keeps the host's OCR engine out of a test about scraper credentials.
        source_analysis_enabled=False,
    )
    # A live scraper reaches real third-party media, so the named-profile reuse
    # gate applies even when the route needs no paid credentials.
    RightsLedger(settings.rights_ledger_path).add(_tiktok_route_grant())
    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_e"],
    )

    async with PreflightService(settings=settings) as service:
        checks = await service.validate(state)

    assert "local TikTok profile discovery available" in checks
    assert "paid scraper credentials present" not in checks


ALCARAZ_SEC_UID = (
    "MS4wLjABAAAALdMsJgFTs5hH2BMpjiCbQ14bb98X-wLit4LeNEDWBB-g3V7rPZf8GFtnnbEwBePD"
)


def test_sec_uid_setting_parses_handle_pairs(tmp_path) -> None:
    settings = _settings(
        tmp_path,
        tiktok_account_sec_uids=f" @example_creator_a={ALCARAZ_SEC_UID} ,",
    )

    assert settings.tiktok_account_sec_uids == {"example_creator_a": ALCARAZ_SEC_UID}
    assert _settings(tmp_path).tiktok_account_sec_uids == {}


@pytest.mark.parametrize(
    "value",
    [
        "example_creator_a=not-a-sec-uid",
        f"example_creator_a/video={ALCARAZ_SEC_UID}",
        "example_creator_a",
    ],
)
def test_sec_uid_setting_rejects_malformed_pairs(tmp_path, value: str) -> None:
    with pytest.raises(ValueError, match="TIKTOK_ACCOUNT_SEC_UIDS"):
        _settings(tmp_path, tiktok_account_sec_uids=value)


def test_mapped_account_is_listed_by_sec_uid_with_impersonation(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Measured 2026-10-14 from the Oracle VM: the profile URL failed 6/6 with
    # "Unable to extract secondary user ID"; tiktokuser:<secUid> with
    # impersonation listed 25 posts 15/15.
    monkeypatch.setattr(
        "services.ytdlp_impersonation.require_impersonation_support",
        lambda: None,
    )
    service = ScraperService(
        settings=_settings(
            tmp_path,
            tiktok_download_impersonation_enabled=True,
            tiktok_account_sec_uids=f"example_creator_a={ALCARAZ_SEC_UID}",
        )
    )

    mapped = service._ytdlp_tiktok_discovery_command("@example_creator_a")
    unmapped = service._ytdlp_tiktok_discovery_command("example_creator_e")

    assert mapped[-2:] == ["--", f"tiktokuser:{ALCARAZ_SEC_UID}"]
    assert mapped[mapped.index("--impersonate") + 1] == "chrome"
    assert unmapped[-2:] == ["--", "https://www.tiktok.com/@example_creator_e"]


class _FinishedProcess:
    returncode = 0


def _fake_ytdlp_listing(monkeypatch: pytest.MonkeyPatch, uploader: str) -> None:
    line = json.dumps(
        {"id": "7000000000000000016", "title": "Rally", "uploader": uploader}
    ).encode()

    async def spawn(_command: list[str], **_kwargs: object) -> _FinishedProcess:
        return _FinishedProcess()

    async def communicate(_process: object, **_kwargs: object) -> tuple[bytes, bytes]:
        return line + b"\n", b""

    monkeypatch.setattr("services.scraper.spawn_process", spawn)
    monkeypatch.setattr("services.scraper.communicate_with_cleanup", communicate)


@pytest.mark.asyncio
async def test_sec_uid_listing_another_uploader_is_reported_not_empty(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_ytdlp_listing(monkeypatch, uploader="renamed.account")
    service = ScraperService(
        settings=_settings(
            tmp_path,
            tiktok_account_sec_uids=f"example_creator_a={ALCARAZ_SEC_UID}",
        )
    )

    with pytest.raises(TikTokProfileDiscoveryError, match="another uploader") as exc:
        await service._request_ytdlp_tiktok_videos("example_creator_a")
    assert not isinstance(
        exc.value, (TikTokProfileEmptyError, TikTokProfileRestrictedError)
    )


@pytest.mark.asyncio
async def test_sec_uid_listing_keeps_the_mapped_accounts_posts(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_ytdlp_listing(monkeypatch, uploader="example_creator_a")
    service = ScraperService(
        settings=_settings(
            tmp_path,
            tiktok_account_sec_uids=f"example_creator_a={ALCARAZ_SEC_UID}",
        )
    )

    result = await service._request_ytdlp_tiktok_videos("example_creator_a")

    assert [item["url"] for item in result["items"]] == [
        "https://www.tiktok.com/@example_creator_a/video/7000000000000000016"
    ]
