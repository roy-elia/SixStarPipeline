"""Route-aware preflight tests that protect paid discovery."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from pydantic import SecretStr

from config import Settings
from models import (
    DiscoveryMode,
    PipelineState,
    Platform,
    TikTokCreatorOptions,
    TikTokPrivacyLevel,
)
import services.preflight as preflight_module
from services.preflight import PreflightService
from services.oauth_tokens import (
    OAuthTokenStore,
    TikTokTokenRecord,
    YouTubeTokenRecord,
)
from services.rights_ledger import RightsGrant, RightsLedger


def _state() -> PipelineState:
    return PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        target_accounts=["example_creator_i"],
    )


def _live_profile_settings(tmp_path, *, accounts: set[str]) -> Settings:
    """Build the minimum live-publisher settings needed for route-rights checks."""

    return Settings(
        mock_mode=True,
        mock_renderer=False,
        mock_telegram=False,
        mock_publisher=False,
        telegram_bot_token="test-token",
        telegram_chat_id="1",
        telegram_allowed_user_ids={1},
        source_rights_confirmed=True,
        approved_source_accounts=accounts,
        rights_ledger_path=tmp_path / "rights.sqlite",
        _env_file=None,
    )


def _live_scraper_settings(tmp_path, *, account: str, **overrides: object) -> Settings:
    """Live-scraper settings whose named profile already holds route rights.

    A live scrape downloads real third-party media whatever the publisher route
    is, so preflight now clears named-profile rights before any discovery call.
    Source analysis is off unless a test asks for it, so the OCR-engine gate
    (tested on its own) does not depend on which engine the CI host has.
    """

    overrides.setdefault("source_analysis_enabled", False)
    settings = Settings(
        mock_mode=True,
        mock_scraper=False,
        approved_source_accounts={account},
        rights_ledger_path=tmp_path / "rights.sqlite",
        _env_file=None,
        **overrides,
    )
    RightsLedger(settings.rights_ledger_path).add(
        _grant(
            account=account,
            source=Platform.YOUTUBE_SHORTS,
            destination=Platform.TIKTOK,
        )
    )
    RightsLedger(settings.rights_ledger_path).add(
        _grant(
            account=account,
            source=Platform.TIKTOK,
            destination=Platform.YOUTUBE_SHORTS,
        )
    )
    return settings


def _grant(*, account: str, source: Platform, destination: Platform) -> RightsGrant:
    now = datetime.now(timezone.utc)
    return RightsGrant(
        source_account=account,
        source_platform=source,
        destination_platforms=frozenset({destination}),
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


def test_named_profile_requires_route_specific_active_rights(tmp_path) -> None:
    settings = _live_profile_settings(tmp_path, accounts={"example_creator_l"})
    RightsLedger(settings.rights_ledger_path).add(
        _grant(
            account="example_creator_l",
            source=Platform.YOUTUBE_SHORTS,
            destination=Platform.TIKTOK,
        )
    )
    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        discovery_mode=DiscoveryMode.PROFILES,
        target_accounts=["example_creator_l"],
    )

    with pytest.raises(ValueError, match="tiktok -> youtube_shorts"):
        PreflightService(settings=settings)._validate_named_source_profiles(state)


def test_named_profile_rights_check_passes_for_matching_route(tmp_path) -> None:
    settings = _live_profile_settings(tmp_path, accounts={"licensed_source"})
    RightsLedger(settings.rights_ledger_path).add(
        _grant(
            account="licensed_source",
            source=Platform.YOUTUBE_SHORTS,
            destination=Platform.TIKTOK,
        )
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        discovery_mode=DiscoveryMode.PROFILES,
        target_accounts=["@licensed_source"],
    )

    checks = PreflightService(settings=settings)._validate_named_source_profiles(state)

    assert "active rights cover 1 primary source profile" in " ".join(checks)


def _unlicensed_backup_state(tmp_path, *, backup: str) -> tuple[object, PipelineState]:
    """A route whose primary is fully licensed and whose one backup is not."""

    settings = _live_profile_settings(
        tmp_path,
        accounts={"licensed_source", "lapsed_backup"},
    )
    RightsLedger(settings.rights_ledger_path).add(
        _grant(
            account="licensed_source",
            source=Platform.YOUTUBE_SHORTS,
            destination=Platform.TIKTOK,
        )
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        discovery_mode=DiscoveryMode.PROFILES,
        target_accounts=["licensed_source"],
        backup_accounts=[backup],
    )
    return settings, state


@pytest.mark.parametrize(
    ("backup", "expected_detail"),
    [
        # An allowlisted backup whose grant lapsed, and one that was never
        # allowlisted at all. Neither may take the licensed primary offline.
        ("lapsed_backup", "no active rights grant for this route"),
        ("unknown_backup", "not in APPROVED_SOURCE_ACCOUNTS"),
    ],
)
def test_unusable_backup_is_dropped_instead_of_failing_the_route(
    tmp_path,
    backup: str,
    expected_detail: str,
) -> None:
    """A backup is optional by construction, so one lapsed grant costs that
    account rather than taking a fully-licensed route dark."""

    settings, state = _unlicensed_backup_state(tmp_path, backup=backup)
    service = PreflightService(settings=settings)

    checks = service._validate_named_source_profiles(state)

    assert service.unusable_backup_accounts == (backup,)
    joined = " ".join(checks)
    assert "active rights cover 1 primary source profile" in joined
    assert "0 of 1 backup source profile(s) hold active rights" in joined
    # Reported loudly enough for an operator scanning the audited run logs.
    assert "WARNING: dropped 1 unusable backup source profile(s)" in joined
    assert expected_detail in joined
    assert backup in joined


@pytest.mark.parametrize("bad_primary", ["lapsed_primary", "unknown_primary"])
def test_unusable_primary_still_fails_preflight_before_any_discovery(
    tmp_path,
    bad_primary: str,
) -> None:
    """A primary without cover is fatal: the route cannot legitimately produce
    anything, so no discovery request may start."""

    settings = _live_profile_settings(
        tmp_path,
        accounts={"licensed_backup", "lapsed_primary"},
    )
    RightsLedger(settings.rights_ledger_path).add(
        _grant(
            account="licensed_backup",
            source=Platform.YOUTUBE_SHORTS,
            destination=Platform.TIKTOK,
        )
    )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        discovery_mode=DiscoveryMode.PROFILES,
        target_accounts=[bad_primary],
        backup_accounts=["licensed_backup"],
    )

    with pytest.raises(ValueError, match=bad_primary):
        PreflightService(settings=settings)._validate_named_source_profiles(state)


def test_fully_licensed_backup_tier_passes_the_same_named_profile_check(
    tmp_path,
) -> None:
    settings = _live_profile_settings(
        tmp_path,
        accounts={"licensed_source", "licensed_backup"},
    )
    for account in ("licensed_source", "licensed_backup"):
        RightsLedger(settings.rights_ledger_path).add(
            _grant(
                account=account,
                source=Platform.YOUTUBE_SHORTS,
                destination=Platform.TIKTOK,
            )
        )
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        discovery_mode=DiscoveryMode.PROFILES,
        target_accounts=["licensed_source"],
        backup_accounts=["licensed_backup"],
    )
    service = PreflightService(settings=settings)

    checks = service._validate_named_source_profiles(state)

    joined = " ".join(checks)
    assert "active rights cover 1 primary source profile" in joined
    assert "1 of 1 backup source profile(s) hold active rights" in joined
    assert "WARNING" not in joined
    assert service.unusable_backup_accounts == ()


def test_search_discovery_defers_profile_rights_check(tmp_path) -> None:
    settings = _live_profile_settings(tmp_path, accounts={"configured"})
    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        discovery_mode=DiscoveryMode.SEARCH,
        target_accounts=["tennis match point"],
    )

    checks = PreflightService(settings=settings)._validate_named_source_profiles(state)

    assert checks == [
        "source profile rights deferred until discovered assets are known"
    ]


@pytest.mark.asyncio
async def test_all_mock_preflight_needs_no_credentials() -> None:
    async with PreflightService(
        settings=Settings(mock_mode=True, _env_file=None)
    ) as preflight:
        checks = await preflight.validate(_state())
    assert checks == ["all selected services are mocked"]


@pytest.mark.asyncio
async def test_preflight_rejects_public_without_opt_in(tmp_path) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite")
    now = datetime.now(timezone.utc)
    ledger.add(
        RightsGrant(
            source_account="example_creator_i",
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
    )

    # Build a valid live Settings, then bypass the Layer-1 config validator via
    # model_copy so preflight's defense-in-depth check is what fails closed.
    base = Settings(
        mock_mode=False,
        mock_telegram=False,
        telegram_allowed_user_ids={1},
        source_rights_confirmed=True,
        approved_source_accounts={"example_creator_i"},
        youtube_privacy_status="public",
        youtube_access_token="tok",
        allow_public_posts=True,
        rights_ledger_path=tmp_path / "rights.sqlite",
        _env_file=None,
    )
    settings = base.model_copy(update={"allow_public_posts": False})

    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_i"],
    )

    async with PreflightService(settings=settings) as preflight:
        with pytest.raises(ValueError, match="ALLOW_PUBLIC_POSTS"):
            preflight._validate_publisher(state)


def test_preflight_rejects_public_posts_from_development_environment(tmp_path) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite")
    now = datetime.now(timezone.utc)
    ledger.add(
        RightsGrant(
            source_account="example_creator_i",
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
    )
    settings = Settings(
        environment="development",
        mock_mode=False,
        mock_telegram=False,
        telegram_allowed_user_ids={1},
        source_rights_confirmed=True,
        approved_source_accounts={"example_creator_i"},
        youtube_privacy_status="public",
        youtube_access_token="tok",
        allow_public_posts=True,
        rights_ledger_path=tmp_path / "rights.sqlite",
        _env_file=None,
    )
    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_i"],
    )

    with pytest.raises(ValueError, match="ENVIRONMENT=production"):
        PreflightService(settings=settings)._validate_publisher(state)


def test_live_youtube_preflight_requires_expected_channel_id(tmp_path) -> None:
    ledger = RightsLedger(tmp_path / "rights.sqlite")
    ledger.add(
        _grant(
            account="example_creator_i",
            source=Platform.TIKTOK,
            destination=Platform.YOUTUBE_SHORTS,
        )
    )
    settings = Settings(
        mock_mode=False,
        mock_telegram=False,
        telegram_allowed_user_ids={1},
        source_rights_confirmed=True,
        approved_source_accounts={"example_creator_i"},
        youtube_access_token="tok",
        rights_ledger_path=tmp_path / "rights.sqlite",
        _env_file=None,
    )
    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_i"],
    )

    with pytest.raises(ValueError, match="YOUTUBE_EXPECTED_CHANNEL_ID"):
        PreflightService(settings=settings)._validate_publisher(state)


@pytest.mark.asyncio
async def test_youtube_destination_identity_mismatch_fails_before_work(
    tmp_path,
) -> None:
    settings = Settings(
        mock_mode=False,
        mock_telegram=False,
        telegram_allowed_user_ids={1},
        source_rights_confirmed=True,
        approved_source_accounts={"example_creator_i"},
        youtube_access_token="tok",
        youtube_expected_channel_id="UC0000000000000000000000",
        publisher_allow_test_endpoints=True,
        _env_file=None,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/channels")
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": "UC1111111111111111111111",
                        "snippet": {
                            "title": "Wrong Channel",
                            "customUrl": "@wrong",
                        },
                    }
                ]
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with PreflightService(settings=settings, client=client) as preflight:
        with pytest.raises(ValueError, match="YOUTUBE_EXPECTED_CHANNEL_ID"):
            await preflight._validate_youtube_destination_identity()
    await client.aclose()


@pytest.mark.asyncio
async def test_missing_live_scraper_key_fails_before_discovery(tmp_path) -> None:
    settings = _live_scraper_settings(tmp_path, account="licensed_tennis")
    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["licensed_tennis"],
    )
    async with PreflightService(settings=settings) as preflight:
        with pytest.raises(ValueError, match="SCRAPER_API_KEY"):
            await preflight.validate(state)


@pytest.mark.asyncio
async def test_local_youtube_discovery_needs_no_scraper_key(tmp_path) -> None:
    settings = _live_scraper_settings(tmp_path, account="example_creator_i")

    async with PreflightService(settings=settings) as preflight:
        checks = await preflight.validate(_state())

    assert "local YouTube discovery available" in checks
    assert not any("SCRAPER_API_KEY" in check for check in checks)



@pytest.mark.asyncio
async def test_macos_vision_ocr_blocks_a_live_cycle_off_macos(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    import services.media_analysis as media_analysis

    settings = _live_scraper_settings(
        tmp_path,
        account="example_creator_i",
        source_analysis_enabled=True,
        source_creator_text_ocr_engine="macos_vision",
    )
    monkeypatch.setattr(media_analysis.sys, "platform", "linux")

    async with PreflightService(settings=settings) as preflight:
        with pytest.raises(ValueError, match="macos_vision only runs on macOS"):
            await preflight.validate(_state())


@pytest.mark.asyncio
async def test_macos_vision_ocr_passes_preflight_on_macos(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    import services.media_analysis as media_analysis

    settings = _live_scraper_settings(
        tmp_path,
        account="example_creator_i",
        source_analysis_enabled=True,
        source_creator_text_ocr_engine="macos_vision",
    )
    monkeypatch.setattr(media_analysis.sys, "platform", "darwin")

    async with PreflightService(settings=settings) as preflight:
        checks = await preflight.validate(_state())

    assert "creator-text OCR engine available (macos_vision)" in checks


@pytest.mark.asyncio
async def test_missing_tesseract_blocks_a_live_cycle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    settings = _live_scraper_settings(
        tmp_path,
        account="example_creator_i",
        source_analysis_enabled=True,
        source_creator_text_ocr_engine="tesseract",
    )
    monkeypatch.setattr("services.media_analysis.shutil.which", lambda _name: None)

    async with PreflightService(settings=settings) as preflight:
        with pytest.raises(ValueError, match="tesseract is not installed"):
            await preflight.validate(_state())


@pytest.mark.asyncio
async def test_live_scraper_rejects_named_profile_without_route_rights(
    tmp_path,
) -> None:
    """A mock publisher is still a real download, so rights gate the scrape."""

    settings = _live_scraper_settings(tmp_path, account="example_creator_i").model_copy(
        update={"approved_source_accounts": frozenset()}
    )

    async with PreflightService(settings=settings) as preflight:
        with pytest.raises(ValueError, match="APPROVED_SOURCE_ACCOUNTS"):
            await preflight.validate(_state())


@pytest.mark.asyncio
async def test_explicit_youtube_apify_fallback_requires_key(tmp_path) -> None:
    settings = _live_scraper_settings(
        tmp_path,
        account="example_creator_i",
        scraper_provider="apify",
        youtube_apify_fallback_enabled=True,
    )

    async with PreflightService(settings=settings) as preflight:
        with pytest.raises(ValueError, match="SCRAPER_API_KEY"):
            await preflight.validate(_state())


@pytest.mark.asyncio
async def test_local_ollama_model_is_checked_without_generation() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/tags"
        return httpx.Response(200, json={"models": [{"name": "qwen2.5:7b"}]})

    settings = Settings(
        mock_mode=True,
        mock_strategist=False,
        llm_provider="ollama",
        ollama_model="qwen2.5:7b",
        ollama_base_url="http://ollama.test:11434",
        _env_file=None,
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with PreflightService(settings=settings, client=client) as preflight:
        checks = await preflight.validate(_state())
    await client.aclose()

    assert checks == ["ollama text model available"]


@pytest.mark.asyncio
async def test_preflight_rejects_known_incomplete_youtube_scopes(tmp_path) -> None:
    token_path = tmp_path / "oauth" / "tokens.json"
    OAuthTokenStore(token_path).save(
        YouTubeTokenRecord(
            access_token="access",
            refresh_token="refresh",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            scopes=("youtube.readonly",),
        )
    )
    settings = Settings(
        mock_mode=True,
        oauth_refresh_enabled=True,
        oauth_token_store_path=token_path,
        _env_file=None,
    )

    async with PreflightService(settings=settings) as preflight:
        with pytest.raises(ValueError, match="youtube.upload scope"):
            preflight._provider_token_ready("youtube")


@pytest.mark.asyncio
async def test_youtube_refresh_preflight_uses_settings_credentials(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token_path = tmp_path / "oauth" / "tokens.json"
    OAuthTokenStore(token_path).save(
        YouTubeTokenRecord(
            access_token="access",
            refresh_token="refresh",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            scopes=("youtube.upload",),
        )
    )
    monkeypatch.delenv("YOUTUBE_CLIENT_ID", raising=False)
    monkeypatch.delenv("YOUTUBE_CLIENT_SECRET", raising=False)
    settings = Settings(
        mock_mode=True,
        oauth_refresh_enabled=True,
        youtube_client_id="settings-client-id",
        youtube_client_secret="settings-client-secret",
        oauth_token_store_path=token_path,
        _env_file=None,
    )

    async with PreflightService(settings=settings) as preflight:
        assert preflight._provider_token_ready("youtube") is True


@pytest.mark.asyncio
async def test_performance_collection_requires_readonly_youtube_scopes(
    tmp_path,
) -> None:
    token_path = tmp_path / "oauth" / "tokens.json"
    OAuthTokenStore(token_path).save(
        YouTubeTokenRecord(
            access_token="access",
            refresh_token="refresh",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            scopes=("youtube.upload",),
        )
    )
    settings = Settings(
        mock_mode=True,
        oauth_refresh_enabled=True,
        youtube_performance_enabled=True,
        youtube_client_id="settings-client-id",
        youtube_client_secret="settings-client-secret",
        oauth_token_store_path=token_path,
        _env_file=None,
    )

    async with PreflightService(settings=settings) as preflight:
        with pytest.raises(ValueError, match="performance scope"):
            preflight._provider_token_ready("youtube")


@pytest.mark.asyncio
async def test_public_tiktok_refresh_record_requires_video_list_scope(tmp_path) -> None:
    token_path = tmp_path / "oauth" / "tokens.json"
    OAuthTokenStore(token_path).save(
        TikTokTokenRecord(
            access_token="access",
            refresh_token="refresh",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            scopes=("video.publish",),
        )
    )
    settings = Settings(
        mock_mode=True,
        oauth_refresh_enabled=True,
        oauth_token_store_path=token_path,
        tiktok_privacy_level="PUBLIC_TO_EVERYONE",
        _env_file=None,
    )

    async with PreflightService(settings=settings) as preflight:
        with pytest.raises(ValueError, match="video.list"):
            preflight._provider_token_ready("tiktok")


def _live_tiktok_publisher_settings(tmp_path, *, token_path) -> Settings:
    """Build live TikTok publishing settings backed by a refresh-token store."""

    return Settings(
        mock_mode=True,
        mock_renderer=False,
        mock_publisher=False,
        mock_telegram=False,
        telegram_bot_token="test-token",
        telegram_chat_id="1",
        telegram_allowed_user_ids={1},
        source_rights_confirmed=True,
        approved_source_accounts={"licensed_source"},
        rights_ledger_path=tmp_path / "rights.sqlite",
        # Preflight now reads the publish ledger to see whether TikTok has
        # already refused this client, so leaving this at its default made
        # these tests read the developer's real ledger and fail on its history.
        publish_ledger_path=tmp_path / "publish.sqlite",
        tiktok_publish_enabled=True,
        tiktok_draft_route_enabled=True,
        tiktok_post_options_confirmed=True,
        tiktok_client_key="client-key",
        tiktok_client_secret="client-secret",
        oauth_refresh_enabled=True,
        oauth_token_store_path=token_path,
        _env_file=None,
    )


def _bootstrap_tiktok_destination(tmp_path, *, refresh_expires_at) -> Settings:
    token_path = tmp_path / "oauth" / "tokens.json"
    OAuthTokenStore(token_path).save(
        TikTokTokenRecord(
            access_token="access",
            refresh_token="refresh",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            refresh_expires_at=refresh_expires_at,
            scopes=("video.publish",),
        )
    )
    settings = _live_tiktok_publisher_settings(tmp_path, token_path=token_path)
    RightsLedger(settings.rights_ledger_path).add(
        _grant(
            account="licensed_source",
            source=Platform.YOUTUBE_SHORTS,
            destination=Platform.TIKTOK,
        )
    )
    return settings


def test_expired_tiktok_refresh_token_fails_before_any_paid_work(tmp_path) -> None:
    settings = _bootstrap_tiktok_destination(
        tmp_path,
        refresh_expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
    )

    with pytest.raises(ValueError, match="authorize_tiktok.py"):
        PreflightService(settings=settings)._validate_publisher(_state())


def test_short_tiktok_refresh_window_warns_without_blocking(tmp_path) -> None:
    settings = _bootstrap_tiktok_destination(
        tmp_path,
        refresh_expires_at=datetime.now(timezone.utc) + timedelta(days=3, hours=1),
    )

    warning = PreflightService(settings=settings)._validate_publisher(_state())

    assert warning is not None
    assert "expires in 3 day(s)" in warning
    assert "authorize_tiktok.py" in warning


def test_healthy_tiktok_refresh_window_reports_no_warning(tmp_path) -> None:
    settings = _bootstrap_tiktok_destination(
        tmp_path,
        refresh_expires_at=datetime.now(timezone.utc) + timedelta(days=200),
    )

    assert PreflightService(settings=settings)._validate_publisher(_state()) is None


@pytest.mark.asyncio
async def test_unavailable_tiktok_privacy_level_fails_before_discovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """The privacy level is pure config, so it must fail before any spend."""

    class PublicOnlyTikTokPublisher:
        def __init__(self, *args: object, **kwargs: object) -> None:
            return None

        async def __aenter__(self) -> "PublicOnlyTikTokPublisher":
            return self

        async def __aexit__(self, *_exc_info: object) -> None:
            return None

        async def fetch_creator_options(self):
            return TikTokCreatorOptions(
                creator_username="mock",
                creator_nickname="Mock TikTok Account",
                privacy_level_options=[TikTokPrivacyLevel.PUBLIC_TO_EVERYONE],
                comment_disabled=False,
                duet_disabled=False,
                stitch_disabled=False,
                max_video_post_duration_sec=600,
            )

    settings = _bootstrap_tiktok_destination(
        tmp_path,
        refresh_expires_at=datetime.now(timezone.utc) + timedelta(days=200),
    )
    monkeypatch.setattr(preflight_module, "TikTokPublisher", PublicOnlyTikTokPublisher)

    async with PreflightService(settings=settings) as preflight:
        with pytest.raises(ValueError, match="privacy level is unavailable"):
            await preflight._validate_tiktok_privacy_level()


def test_blank_static_access_token_does_not_read_as_configured(tmp_path) -> None:
    """A blank access token must not satisfy the publisher gate.

    ``_provider_token_ready`` used to answer ``bool(static)``. A SecretStr that
    wraps whitespace is truthy, so a truthiness test would report a credential
    that cannot authenticate anything as present. Settings drops blanks at the
    boundary, so ``model_copy`` is what installs the value the gate must reject.
    """

    settings = Settings(
        mock_mode=False,
        mock_telegram=False,
        telegram_allowed_user_ids={1},
        source_rights_confirmed=True,
        approved_source_accounts={"example_creator_i"},
        youtube_access_token="tok",
        tiktok_access_token="tok",
        youtube_expected_channel_id="UC0000000000000000000000",
        rights_ledger_path=tmp_path / "rights.sqlite",
        _env_file=None,
    )
    blank = settings.model_copy(
        update={
            "youtube_access_token": SecretStr("   "),
            "tiktok_access_token": SecretStr(""),
        }
    )

    # The trap: the blank token still passes a plain truthiness test.
    assert bool(blank.youtube_access_token) is True

    assert PreflightService(settings=settings)._provider_token_ready("youtube") is True
    assert PreflightService(settings=settings)._provider_token_ready("tiktok") is True
    assert PreflightService(settings=blank)._provider_token_ready("youtube") is False
    assert PreflightService(settings=blank)._provider_token_ready("tiktok") is False


@pytest.mark.asyncio
async def test_blank_scraper_api_key_still_blocks_paid_discovery(tmp_path) -> None:
    """The paid-discovery gate must reject a key that carries no credential."""

    settings = _live_scraper_settings(
        tmp_path,
        account="example_creator_i",
        scraper_provider="apify",
        scraper_api_key="paid-key",
    )
    blank = settings.model_copy(update={"scraper_api_key": SecretStr("   ")})

    state = PipelineState(
        source_platform=Platform.TIKTOK,
        destination_platform=Platform.YOUTUBE_SHORTS,
        target_accounts=["example_creator_i"],
        discovery_mode=DiscoveryMode.PROFILES,
    )

    async with PreflightService(settings=blank) as preflight:
        with pytest.raises(ValueError, match="paid discovery requires SCRAPER_API_KEY"):
            await preflight.validate(state)


UNAUDITED_403 = (
    "HTTPStatusError HTTP 403 Forbidden "
    "(unaudited_client_can_only_post_to_private_accounts)"
)


def _tiktok_publisher_settings(tmp_path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "mock_mode": True,
        "mock_publisher": False,
        "mock_renderer": False,
        "mock_telegram": False,
        "telegram_bot_token": "test-token",
        "telegram_chat_id": "1",
        "telegram_allowed_user_ids": {1},
        "source_rights_confirmed": True,
        "approved_source_accounts": {"example_creator_i"},
        "tiktok_publish_enabled": True,
        "tiktok_post_options_confirmed": True,
        "tiktok_access_token": SecretStr("test-tiktok-token"),
        "tiktok_client_audited": False,
        "tiktok_privacy_level": TikTokPrivacyLevel.SELF_ONLY,
        "publish_ledger_path": tmp_path / "publish.sqlite",
        "rights_ledger_path": tmp_path / "rights.sqlite",
        "_env_file": None,
    }
    values.update(overrides)
    settings = Settings(**values)
    RightsLedger(settings.rights_ledger_path).add(
        _grant(
            account="example_creator_i",
            source=Platform.YOUTUBE_SHORTS,
            destination=Platform.TIKTOK,
        )
    )
    return settings


def _record_tiktok_failure(settings: Settings, error_message: str) -> None:
    """Put one terminal TikTok publish failure in the ledger."""

    from services.publish_ledger import PublishLedger

    ledger = PublishLedger(settings=settings)
    ledger.claim(
        thread_id="burned-cycle",
        source_platform=Platform.YOUTUBE_SHORTS,
        source_key="youtube_shorts:burned",
        destination_platform=Platform.TIKTOK,
        render_id="render-burned",
        content_sha256="b" * 64,
    )
    ledger.mark_needs_reconciliation(
        thread_id="burned-cycle",
        platform=Platform.TIKTOK,
        render_id="render-burned",
        error_message=error_message,
    )


def test_cross_platform_direct_post_is_refused_before_a_render(tmp_path) -> None:
    """One 403 is TikTok's answer; a second costs a whole cycle to hear it again.

    Observed 2026-08-11: discovery, download, vision, render and a human
    approval all completed, and TikTok then refused the post outright. Nothing
    upstream can change that verdict, so spending the next cycle to collect it
    again wastes the render and, worse, asks for an approval that cannot be
    honoured.
    """

    settings = _tiktok_publisher_settings(tmp_path)
    _record_tiktok_failure(settings, UNAUDITED_403)

    with pytest.raises(ValueError, match="cross-platform repurposing"):
        PreflightService(settings=settings)._validate_publisher(_state())


def test_audited_flag_does_not_override_direct_post_product_eligibility(tmp_path) -> None:
    """An account-state flag cannot make a cross-platform product eligible."""

    settings = _tiktok_publisher_settings(
        tmp_path,
        tiktok_client_audited=True,
        tiktok_privacy_level=TikTokPrivacyLevel.PUBLIC_TO_EVERYONE,
        allow_public_posts=True,
    )
    _record_tiktok_failure(settings, UNAUDITED_403)

    with pytest.raises(ValueError, match="creator-original"):
        PreflightService(settings=settings)._validate_publisher(_state())


def test_an_unrelated_failure_does_not_override_direct_post_product_policy(
    tmp_path,
) -> None:
    """A transient provider failure does not make this product eligible."""

    settings = _tiktok_publisher_settings(tmp_path)
    _record_tiktok_failure(settings, "HTTPStatusError HTTP 503 Service Unavailable")

    with pytest.raises(ValueError, match="cross-platform repurposing"):
        PreflightService(settings=settings)._validate_publisher(_state())


def test_direct_post_without_prior_failure_is_still_product_blocked(tmp_path) -> None:
    """Provider history is not the product-eligibility decision."""

    settings = _tiktok_publisher_settings(tmp_path)

    with pytest.raises(ValueError, match="Inbox handoff"):
        PreflightService(settings=settings)._validate_publisher(_state())


def test_the_403_stops_blocking_when_the_draft_route_is_on(tmp_path) -> None:
    """The audit gates Direct Post, not the inbox.

    Verified live 2026-08-14: inbox init returned 200 from this unaudited
    client while Direct Post still refused with the 403. Keeping the whole
    route blocked would then be refusing work TikTok is willing to accept.
    """

    settings = _tiktok_publisher_settings(
        tmp_path,
        tiktok_draft_route_enabled=True,
        tiktok_post_options_confirmed=False,
    )
    _record_tiktok_failure(settings, UNAUDITED_403)

    PreflightService(settings=settings)._validate_publisher(_state())
