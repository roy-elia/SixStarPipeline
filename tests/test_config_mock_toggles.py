"""Settings tests for global and per-service mock toggles."""

from __future__ import annotations

import os
from datetime import datetime, time, timezone
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from config import Settings, secret_value, unknown_env_file_keys
from conftest import _AMBIENT_ENV_KEYS, _DELIBERATE_TEST_ENV_KEYS

_REPOSITORY_ROOT = Path(__file__).resolve().parent.parent


def _pinned_requirements(path: Path) -> list[str]:
    """Return the requirement lines of a pip requirements file."""

    return [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_ambient_environment_cannot_leak_into_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The autouse conftest fixture must strip every settings-shaped variable.

    ``_env_file=None`` suppresses only the dotenv file; pydantic still reads
    ``os.environ``. An operator who exported a field name in their shell would
    otherwise silently override a default no test passed, and a safety test
    could pass against settings it never asked for.
    """

    # Nothing a field could be exported under is missing from the fixture's list.
    assert {name.upper() for name in Settings.model_fields} <= set(_AMBIENT_ENV_KEYS)

    # The fixture has already run for this test, so the ambient environment is
    # clean apart from the keys conftest sets on purpose, which point at a
    # pytest temp directory rather than anything the operator exported.
    leaked = [key for key in _AMBIENT_ENV_KEYS if key in os.environ]
    assert sorted(set(leaked) - _DELIBERATE_TEST_ENV_KEYS) == []
    for key in _DELIBERATE_TEST_ENV_KEYS:
        assert "pytest-" in os.environ[key]
    assert Settings(_env_file=None).source_rights_confirmed is False

    # The hazard the fixture exists for is real: setting the variable after the
    # fixture ran does reach the model, rights gate included.
    monkeypatch.setenv("SOURCE_RIGHTS_CONFIRMED", "true")
    assert Settings(_env_file=None).source_rights_confirmed is True


def test_runtime_requirements_carry_no_test_only_pins() -> None:
    """Token-holding runtime venvs must not install test tooling."""

    runtime = _pinned_requirements(_REPOSITORY_ROOT / "requirements.txt")
    development = _pinned_requirements(_REPOSITORY_ROOT / "requirements-dev.txt")

    assert [line for line in runtime if line.startswith("pytest")] == []
    assert [line for line in development if line.startswith("pytest==")]
    assert [line for line in development if line.startswith("pytest-asyncio==")]


def test_scheduler_audience_window_parses_local_time_and_timezone() -> None:
    settings = Settings(
        scheduler_posting_window_enabled=True,
        scheduler_timezone="Asia/Nicosia",
        scheduler_posting_window_start="17:00",
        scheduler_posting_window_end="20:00",
        _env_file=None,
    )

    assert settings.scheduler_posting_window_start == time(17, 0)
    assert settings.scheduler_posting_window_end == time(20, 0)


def test_scheduler_parses_and_selects_weekday_audience_windows() -> None:
    settings = Settings(
        scheduler_posting_window_enabled=True,
        scheduler_timezone="America/Toronto",
        scheduler_posting_window_start="08:00",
        scheduler_posting_window_end="14:00",
        scheduler_posting_windows_by_weekday={
            "mon": ["10:00", "11:00"],
            "sun": ["08:00", "14:00"],
        },
        _env_file=None,
    )

    assert settings.scheduler_posting_window_at(
        datetime(2026, 7, 12, 14, 0, tzinfo=timezone.utc)
    ) == (time(8, 0), time(14, 0))
    assert settings.scheduler_posting_window_at(
        datetime(2026, 7, 13, 14, 0, tzinfo=timezone.utc)
    ) == (time(10, 0), time(11, 0))


def test_scheduler_rejects_invalid_weekday_audience_windows() -> None:
    with pytest.raises(ValueError, match="keys must be mon..sun"):
        Settings(
            scheduler_posting_windows_by_weekday={"monday": ["10:00", "11:00"]},
            _env_file=None,
        )

    with pytest.raises(ValueError, match="start and end must differ"):
        Settings(
            scheduler_posting_windows_by_weekday={"mon": ["10:00", "10:00"]},
            _env_file=None,
        )


def test_scheduler_timezone_switches_at_configured_instant() -> None:
    settings = Settings(
        scheduler_timezone="Asia/Nicosia",
        scheduler_timezone_after_transition="America/Toronto",
        scheduler_timezone_transition_at="2026-08-25T04:00:00Z",
        _env_file=None,
    )

    assert settings.scheduler_timezone_at(
        datetime(2026, 8, 25, 3, 59, tzinfo=timezone.utc)
    ) == "Asia/Nicosia"
    assert settings.scheduler_timezone_at(
        datetime(2026, 8, 25, 4, 0, tzinfo=timezone.utc)
    ) == "America/Toronto"


def test_scheduler_audience_window_rejects_invalid_configuration() -> None:
    with pytest.raises(ValueError, match="valid IANA timezone"):
        Settings(scheduler_timezone="Mars/Olympus", _env_file=None)

    with pytest.raises(ValueError, match="must differ"):
        Settings(
            scheduler_posting_window_enabled=True,
            scheduler_posting_window_start="18:00",
            scheduler_posting_window_end="18:00",
            _env_file=None,
        )
    with pytest.raises(ValueError, match="configured together"):
        Settings(
            scheduler_timezone_after_transition="America/Toronto",
            _env_file=None,
        )


def test_high_edit_vision_salvage_ceiling_cannot_weaken_primary_gate() -> None:
    with pytest.raises(ValueError, match="cannot be below"):
        Settings(
            source_max_scene_change_count=10,
            source_vision_salvage_max_scene_change_count=9,
            _env_file=None,
        )


def test_high_edit_vision_scores_cannot_weaken_primary_quality_floor() -> None:
    with pytest.raises(ValueError, match="ACTION_SCORE cannot be below"):
        Settings(
            source_vision_min_action_score=8,
            source_vision_high_edit_min_action_score=7,
            _env_file=None,
        )
    with pytest.raises(ValueError, match="VIRAL_SCORE cannot be below"):
        Settings(
            source_vision_min_viral_moment_score=8,
            source_vision_high_edit_min_viral_score=7,
            _env_file=None,
        )


def test_global_mock_mode_defaults_every_service_to_mock() -> None:
    settings = Settings(mock_mode=True, _env_file=None)

    assert settings.use_mock_scraper is True
    assert settings.use_mock_strategist is True
    assert settings.use_mock_renderer is True
    assert settings.use_mock_telegram is True
    assert settings.use_mock_optimizer is True
    assert settings.use_mock_publisher is True


def test_service_override_can_enable_one_live_component() -> None:
    settings = Settings(mock_mode=True, mock_renderer=False, _env_file=None)

    assert settings.use_mock_scraper is True
    assert settings.use_mock_renderer is False
    assert settings.use_mock_publisher is True


def test_service_override_can_keep_publisher_mocked_when_global_live() -> None:
    settings = Settings(
        mock_mode=False,
        mock_publisher=True,
        telegram_allowed_user_ids={12345},
        _env_file=None,
    )

    assert settings.use_mock_scraper is False
    assert settings.use_mock_renderer is False
    assert settings.use_mock_publisher is True


def test_production_rejects_global_mock_mode() -> None:
    with pytest.raises(ValueError, match="ENVIRONMENT=production requires"):
        Settings(environment="production", mock_mode=True, _env_file=None)


def test_production_rejects_any_service_mock_override() -> None:
    with pytest.raises(ValueError, match="mocked services: publisher"):
        Settings(
            environment="production",
            mock_mode=False,
            mock_publisher=True,
            _env_file=None,
        )


def test_mock_telegram_cannot_feed_live_publisher() -> None:
    with pytest.raises(ValueError, match="MOCK_TELEGRAM=true"):
        Settings(
            mock_mode=True,
            mock_publisher=False,
            _env_file=None,
        )


def test_live_publisher_validates_without_host_allowlist() -> None:
    settings = Settings(
        mock_mode=False,
        source_rights_confirmed=True,
        approved_source_accounts={"example_creator_i"},
        telegram_allowed_user_ids={12345},
        _env_file=None,
    )

    assert settings.use_mock_publisher is False
    assert settings.use_mock_telegram is False


def test_tournament_override_requires_complete_lifecycle_metadata() -> None:
    with pytest.raises(ValueError, match="requires matching"):
        Settings(
            youtube_search_tournament_override="Wimbledon",
            _env_file=None,
        )

    settings = Settings(
        youtube_search_tournament_override="  Queen's   Club  ",
        youtube_search_tournament_override_year=2026,
        youtube_search_tournament_override_expires_at="2099-07-31T00:00:00Z",
        _env_file=None,
    )

    assert settings.youtube_search_tournament_override == "Queen's Club"
    assert settings.youtube_search_tournament_override_year == 2026


def test_tournament_override_rejects_unsafe_or_expired_values() -> None:
    with pytest.raises(ValueError, match="safe ASCII"):
        Settings(
            youtube_search_tournament_override="Wimbledon; whoami",
            youtube_search_tournament_override_year=2026,
            youtube_search_tournament_override_expires_at="2099-07-31T00:00:00Z",
            _env_file=None,
        )


def test_clean_source_substitution_requires_local_discovery_and_accounts() -> None:
    with pytest.raises(ValueError, match="requires YOUTUBE_DISCOVERY_PROVIDER=yt_dlp"):
        Settings(
            youtube_discovery_provider="configured",
            youtube_clean_source_substitution_enabled=True,
            _env_file=None,
        )
    with pytest.raises(ValueError, match="cannot be empty"):
        Settings(
            youtube_clean_source_substitution_enabled=True,
            youtube_clean_replacement_allowed_accounts="",
            _env_file=None,
        )


def test_clean_source_substitution_cannot_be_enabled_with_the_default_allow_list() -> None:
    # Six Star ships with no official replacement channels: the only official
    # GTA footage is Rockstar's own, which the channel may not repost.
    assert Settings(_env_file=None).youtube_clean_replacement_allowed_accounts == frozenset()
    with pytest.raises(ValueError, match="cannot be empty"):
        Settings(youtube_clean_source_substitution_enabled=True, _env_file=None)


def test_primary_youtube_search_requires_bounded_search() -> None:
    with pytest.raises(ValueError, match="YOUTUBE_SEARCH_FALLBACK_ENABLED"):
        Settings(
            youtube_search_primary_enabled=True,
            youtube_search_fallback_enabled=False,
            _env_file=None,
        )

    settings = Settings(
        youtube_search_primary_enabled=True,
        youtube_search_fallback_enabled=True,
        _env_file=None,
    )
    assert settings.youtube_search_primary_enabled is True


def test_trend_external_search_is_opt_in_and_provider_bound() -> None:
    settings = Settings(_env_file=None)

    assert settings.trend_intelligence_enabled is True
    assert settings.trend_intelligence_external_search_enabled is False

    with pytest.raises(ValueError, match="requires YOUTUBE_DISCOVERY_PROVIDER=yt_dlp"):
        Settings(
            trend_intelligence_external_search_enabled=True,
            youtube_discovery_provider="configured",
            _env_file=None,
        )

    settings = Settings(
        youtube_discovery_provider="yt_dlp",
        trend_intelligence_external_search_enabled=True,
        trend_intelligence_queries="tennis match point|tennis hot shot",
        _env_file=None,
    )
    assert settings.trend_intelligence_queries == (
        "tennis match point",
        "tennis hot shot",
    )


def test_clean_replacement_accounts_are_normalized_from_csv() -> None:
    settings = Settings(
        youtube_clean_source_substitution_enabled=True,
        youtube_clean_replacement_allowed_accounts="@TennisTV, ATPTOUR",
        _env_file=None,
    )

    assert settings.youtube_clean_replacement_allowed_accounts == frozenset(
        {"tennistv", "atptour"}
    )
    with pytest.raises(ValueError, match="has expired"):
        Settings(
            youtube_search_tournament_override="Wimbledon",
            youtube_search_tournament_override_year=2026,
            youtube_search_tournament_override_expires_at="2020-07-31T00:00:00Z",
            _env_file=None,
        )


def test_source_watermark_cleanup_accounts_are_explicit_and_normalized() -> None:
    settings = Settings(
        source_watermark_cleanup_accounts="@example_creator_d, example_creator_i",
        _env_file=None,
    )

    assert settings.source_watermark_cleanup_accounts == frozenset(
        {"example_creator_d", "example_creator_i"}
    )


def test_same_moment_matching_requires_clean_substitution() -> None:
    with pytest.raises(
        ValueError,
        match="requires YOUTUBE_CLEAN_SOURCE_SUBSTITUTION_ENABLED",
    ):
        Settings(
            youtube_same_moment_match_enabled=True,
            _env_file=None,
        )


def test_official_alternative_requires_same_moment_matching() -> None:
    with pytest.raises(
        ValueError,
        match="requires YOUTUBE_SAME_MOMENT_MATCH_ENABLED",
    ):
        Settings(
            youtube_official_alternative_enabled=True,
            _env_file=None,
        )


def test_same_moment_matching_rejects_impossible_scan_window() -> None:
    with pytest.raises(ValueError, match="MAX_SCAN_SECONDS is too short"):
        Settings(
            youtube_clean_source_substitution_enabled=True,
            youtube_clean_replacement_allowed_accounts="tennistv",
            youtube_same_moment_match_enabled=True,
            youtube_same_moment_max_scan_seconds=30,
            youtube_same_moment_min_source_coverage=1.0,
            _env_file=None,
        )


def test_segment_mining_requires_analysis_and_bounded_settings() -> None:
    with pytest.raises(ValueError, match="requires SOURCE_ANALYSIS_ENABLED"):
        Settings(
            source_segment_mining_enabled=True,
            source_analysis_enabled=False,
            _env_file=None,
        )
    with pytest.raises(ValueError, match="greater than MAX_SOURCE_DURATION_SECONDS"):
        Settings(
            source_segment_max_duration_seconds=90,
            _env_file=None,
        )
    with pytest.raises(ValueError, match="cannot exceed"):
        Settings(
            source_segment_target_duration_seconds=30,
            source_segment_scan_stride_seconds=31,
            _env_file=None,
        )
    with pytest.raises(ValueError, match="CANDIDATE_LIMIT cannot exceed"):
        Settings(
            source_analysis_candidate_limit=1,
            source_segment_candidate_limit=2,
            _env_file=None,
        )
    with pytest.raises(ValueError, match="at least four frames"):
        Settings(
            source_segment_mining_enabled=True,
            source_vision_enabled=True,
            source_vision_frame_count=7,
            source_segment_visual_candidate_count=2,
            _env_file=None,
        )


def test_preview_gate_requires_mining_and_two_stage_vision_capacity(tmp_path) -> None:
    with pytest.raises(ValueError, match="requires SOURCE_SEGMENT_MINING_ENABLED"):
        Settings(source_preview_enabled=True, _env_file=None)

    with pytest.raises(ValueError, match="at least 2"):
        Settings(
            source_preview_enabled=True,
            source_segment_mining_enabled=True,
            source_vision_enabled=True,
            source_vision_candidate_limit=1,
            _env_file=None,
        )

    with pytest.raises(ValueError, match="must differ"):
        Settings(
            source_preview_enabled=True,
            source_segment_mining_enabled=True,
            source_preview_cache_dir=tmp_path,
            source_cache_dir=tmp_path,
            _env_file=None,
        )


def test_remote_inpainting_requires_signed_exact_https_endpoint() -> None:
    common = {
        "video_inpainting_backend": "propainter_remote",
        "source_rights_confirmed": True,
        "source_watermark_cleanup_accounts": {"licensed_source"},
        "propainter_noncommercial_use_confirmed": True,
        "propainter_remote_shared_secret": "s" * 32,
    }
    with pytest.raises(ValueError, match="REMOTE_URL is required"):
        Settings(**common, _env_file=None)
    with pytest.raises(ValueError, match="must use HTTPS"):
        Settings(
            **common,
            propainter_remote_url="http://gpu.example/v1/inpaint",
            _env_file=None,
        )
    with pytest.raises(ValueError, match="exact /v1/inpaint"):
        Settings(
            **common,
            propainter_remote_url="https://gpu.example/v1/inpaint?debug=true",
            _env_file=None,
        )

    settings = Settings(
        **common,
        propainter_remote_url="https://gpu.example/v1/inpaint",
        _env_file=None,
    )
    assert settings.video_inpainting_backend == "propainter_remote"


def test_remote_inpainting_allows_loopback_http_only_in_development() -> None:
    values = {
        "video_inpainting_backend": "propainter_remote",
        "source_rights_confirmed": True,
        "approved_source_accounts": {"licensed_source"},
        "source_watermark_cleanup_accounts": {"licensed_source"},
        "propainter_commercial_license_reference": "commercial-license",
        "propainter_remote_url": "http://127.0.0.1:8765/v1/inpaint",
        "propainter_remote_shared_secret": "s" * 32,
        "telegram_allowed_user_ids": {12345},
        "mock_mode": False,
    }
    assert Settings(**values, _env_file=None).environment == "development"
    with pytest.raises(ValueError, match="must use HTTPS"):
        Settings(**values, environment="production", _env_file=None)


def test_blank_optional_gpu_worker_values_remain_disabled() -> None:
    settings = Settings(
        propainter_remote_url="",
        propainter_remote_shared_secret="",
        gpu_worker_shared_secret="",
        _env_file=None,
    )
    assert settings.propainter_remote_url is None
    assert settings.propainter_remote_shared_secret is None
    assert settings.gpu_worker_shared_secret is None


def test_approved_source_accounts_default_blocks_live_publishing() -> None:
    assert Settings(_env_file=None).approved_source_accounts == frozenset()

    with pytest.raises(ValueError, match="APPROVED_SOURCE_ACCOUNTS is required"):
        Settings(
            mock_mode=False,
            source_rights_confirmed=True,
            telegram_allowed_user_ids={12345},
            _env_file=None,
        )


def test_live_publishing_rejects_emptied_source_host_suffixes() -> None:
    with pytest.raises(ValueError, match="TIKTOK_SOURCE_HOST_SUFFIXES cannot be"):
        Settings(
            mock_mode=False,
            source_rights_confirmed=True,
            approved_source_accounts={"example_creator_i"},
            telegram_allowed_user_ids={12345},
            tiktok_source_host_suffixes="",
            _env_file=None,
        )


def test_credential_bearing_api_base_urls_are_pinned() -> None:
    with pytest.raises(ValueError, match="TELEGRAM_API_BASE_URL must use"):
        Settings(telegram_api_base_url="http://api.telegram.org", _env_file=None)
    with pytest.raises(ValueError, match="TELEGRAM_API_BASE_URL must use"):
        Settings(telegram_api_base_url="https://api.telegram.org.evil.net", _env_file=None)
    with pytest.raises(ValueError, match="APIFY_API_BASE_URL must use"):
        Settings(apify_api_base_url="https://evil.example.com/v2", _env_file=None)


def test_vsr_license_gate_mirrors_the_propainter_gate() -> None:
    common = {
        "video_inpainting_backend": "vsr_local",
        "source_rights_confirmed": True,
        "approved_source_accounts": {"licensed_source"},
        "source_watermark_cleanup_accounts": {"licensed_source"},
    }

    acknowledged = Settings(
        **common,
        vsr_noncommercial_use_confirmed=True,
        mock_mode=True,
        _env_file=None,
    )
    assert acknowledged.vsr_license_reference is None

    with pytest.raises(ValueError, match="live publishing with VSR"):
        Settings(
            **common,
            vsr_noncommercial_use_confirmed=True,
            mock_mode=False,
            telegram_allowed_user_ids={12345},
            _env_file=None,
        )


def test_unknown_env_file_keys_are_reported(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\n"
        "MOCK_MODE=true\n"
        "export SOURCE_VISION_REQUIRE=true\n"
        "YOUTUBE_REFRESH_TOKEN=passthrough\n"
        "PUBLISHER_ALLOWED_VIDEO_HOSTS=stale\n",
        encoding="utf-8",
    )

    assert unknown_env_file_keys(env_file) == (
        "SOURCE_VISION_REQUIRE",
        "PUBLISHER_ALLOWED_VIDEO_HOSTS",
    )
    assert unknown_env_file_keys(tmp_path / "missing.env") == ()


def test_credential_settings_are_secret_and_reject_blanks() -> None:
    """Credentials must redact themselves and never wrap an empty string.

    A plain ``str`` credential is one careless log line, repr or exception away
    from disclosure, and a blank one that survives parsing reads as configured
    at every gate that tests it.
    """

    credential_fields = (
        "scraper_api_key",
        "telegram_bot_token",
        "telegram_chat_id",
        "youtube_access_token",
        "youtube_client_secret",
        "tiktok_access_token",
        "tiktok_client_secret",
        "propainter_remote_shared_secret",
        "gpu_worker_shared_secret",
    )
    # The GPU secrets carry their own 32-byte minimum, so use one value that
    # satisfies every field under test.
    plaintext = "s3cret-value-padded-to-thirty-two-bytes"
    populated = Settings(
        _env_file=None,
        **{name: plaintext for name in credential_fields},
    )
    blank = Settings(
        _env_file=None,
        **{name: "   " for name in credential_fields},
    )

    for name in credential_fields:
        assert isinstance(getattr(populated, name), SecretStr), name
        assert str(getattr(populated, name)) == "**********", name
        assert secret_value(getattr(populated, name)) == plaintext, name
        assert getattr(blank, name) is None, name

    assert plaintext not in repr(populated)


def test_secret_value_unwraps_only_usable_credentials() -> None:
    assert secret_value(None) is None
    assert secret_value(SecretStr("")) is None
    assert secret_value(SecretStr("  \t ")) is None
    assert secret_value(SecretStr(" token ")) == " token "


def test_short_action_windows_are_configurable() -> None:
    """A 22s window must be expressible: completion is what Shorts reward.

    The bound used to start at 30s, which made the shorter, higher-completion
    edit unrepresentable, and MIN_SOURCE_DURATION_SECONDS defaulted above it so
    a single point that was already the right length was discarded unseen.
    """

    settings = Settings(
        mock_mode=True,
        source_segment_target_duration_seconds=22,
        min_source_duration_seconds=15,
        _env_file=None,
    )

    assert settings.source_segment_target_duration_seconds == 22
    assert settings.min_source_duration_seconds == 15

    rescue = Settings(
        mock_mode=True,
        source_analysis_enabled=True,
        source_segment_mining_enabled=True,
        source_segment_target_duration_seconds=22,
        source_short_edit_rescue_enabled=True,
        min_source_duration_seconds=20,
        _env_file=None,
    )
    assert rescue.source_short_edit_rescue_min_seconds == 20

    with pytest.raises(ValidationError, match="between 30.0 and 45.0"):
        Settings(
            mock_mode=True,
            source_analysis_enabled=True,
            source_segment_mining_enabled=True,
            source_segment_target_duration_seconds=22,
            _env_file=None,
        )

    with pytest.raises(
        ValidationError,
        match="MIN_SOURCE_DURATION_SECONDS cannot exceed",
    ):
        Settings(
            mock_mode=True,
            source_short_edit_rescue_enabled=True,
            _env_file=None,
        )

    with pytest.raises(ValidationError):
        Settings(
            mock_mode=True,
            source_segment_target_duration_seconds=14,
            _env_file=None,
        )


def test_source_age_policy_defaults_preserve_existing_behaviour() -> None:
    settings = Settings(mock_mode=True, _env_file=None)

    assert settings.source_min_age_days == 0.0
    assert settings.primary_source_ignores_max_age is False


def test_source_age_window_is_configurable_for_a_deliberate_schedule() -> None:
    settings = Settings(
        mock_mode=True,
        source_min_age_days=7,
        max_source_age_days=90,
        primary_source_ignores_max_age=True,
        _env_file=None,
    )

    assert settings.source_min_age_days == 7.0
    assert settings.primary_source_ignores_max_age is True


def test_an_empty_source_age_window_fails_closed_at_startup() -> None:
    """A floor at or above the ceiling leaves no source that could ever qualify.

    The ceiling still applies to the backup tier and to every search-discovered
    source even when the primary tier is exempted, so this is an error whatever
    PRIMARY_SOURCE_IGNORES_MAX_AGE is set to.
    """

    for ignores_max_age in (False, True):
        with pytest.raises(ValidationError) as excinfo:
            Settings(
                mock_mode=True,
                source_min_age_days=90,
                max_source_age_days=90,
                primary_source_ignores_max_age=ignores_max_age,
                _env_file=None,
            )
        assert "SOURCE_MIN_AGE_DAYS must be less than MAX_SOURCE_AGE_DAYS" in str(
            excinfo.value
        )

    with pytest.raises(ValidationError):
        Settings(
            mock_mode=True,
            source_min_age_days=120,
            max_source_age_days=90,
            _env_file=None,
        )


def test_negative_source_min_age_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Settings(mock_mode=True, source_min_age_days=-1, _env_file=None)


def test_age_floor_cannot_exceed_the_paid_provider_discovery_window() -> None:
    """MAX_SOURCE_AGE_DAYS is not the real ceiling on a paid route.

    The Apify actor is asked for posts no older than APIFY_OLDEST_POST_AGE_DAYS,
    so a floor at or above that leaves an empty window even while the floor is
    comfortably below MAX_SOURCE_AGE_DAYS.
    """

    with pytest.raises(ValidationError, match="APIFY_OLDEST_POST_AGE_DAYS"):
        Settings(
            mock_mode=True,
            source_min_age_days=45.0,
            max_source_age_days=90,
            apify_oldest_post_age_days=30,
            youtube_discovery_provider="configured",
            scraper_provider="apify",
            youtube_apify_fallback_enabled=True,
            _env_file=None,
        )

    # The same floor is fine when no paid provider is reachable.
    free_route = Settings(
        mock_mode=True,
        source_min_age_days=45.0,
        max_source_age_days=90,
        apify_oldest_post_age_days=30,
        youtube_discovery_provider="yt_dlp",
        tiktok_discovery_provider="yt_dlp",
        _env_file=None,
    )
    assert free_route.source_min_age_days == 45.0

    # And the operator's configured week is accepted against the default window.
    assert Settings(
        mock_mode=True, source_min_age_days=7.0, _env_file=None
    ).source_min_age_days == 7.0


def test_creative_experiment_requires_owned_post_measurement() -> None:
    with pytest.raises(ValidationError, match="YOUTUBE_PERFORMANCE_ENABLED"):
        Settings(
            mock_mode=True,
            creative_experiment_enabled=True,
            youtube_performance_enabled=False,
            _env_file=None,
        )

    settings = Settings(
        mock_mode=True,
        creative_experiment_enabled=True,
        youtube_performance_enabled=True,
        _env_file=None,
    )
    assert settings.creative_analysis_variant_share == 0.5

    for invalid_share in (0.0, 1.0):
        with pytest.raises(ValidationError):
            Settings(
                mock_mode=True,
                creative_experiment_enabled=True,
                youtube_performance_enabled=True,
                creative_analysis_variant_share=invalid_share,
                _env_file=None,
            )
