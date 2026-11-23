"""Route resolution tests for cross-platform pipeline runs."""

from __future__ import annotations

from argparse import Namespace

import pytest

from models import DiscoveryMode, PipelineRoute, PipelineState, Platform
from run_pipeline import _resolve_discovery_targets, _resolve_platforms, parse_args


def _args(
    route: PipelineRoute,
    *,
    source_platform: str | None = None,
    destination_platform: str | None = None,
    platform: str | None = None,
    accounts: list[str] | None = None,
    discovery_mode: str | None = None,
    queries: list[str] | None = None,
) -> Namespace:
    return Namespace(
        route=route.value,
        source_platform=source_platform,
        destination_platform=destination_platform,
        platform=platform,
        accounts=accounts or [],
        discovery_mode=discovery_mode,
        queries=queries or [],
    )


def test_youtube_to_tiktok_route_defaults() -> None:
    assert _resolve_platforms(_args(PipelineRoute.YOUTUBE_TO_TIKTOK)) == (
        Platform.YOUTUBE_SHORTS,
        Platform.TIKTOK,
    )


def test_tiktok_to_youtube_route_defaults() -> None:
    assert _resolve_platforms(_args(PipelineRoute.TIKTOK_TO_YOUTUBE)) == (
        Platform.TIKTOK,
        Platform.YOUTUBE_SHORTS,
    )


def test_platform_alias_sets_destination_platform() -> None:
    assert _resolve_platforms(
        _args(PipelineRoute.TIKTOK_TO_YOUTUBE, platform="youtube_shorts")
    ) == (
        Platform.TIKTOK,
        Platform.YOUTUBE_SHORTS,
    )


def test_rejects_same_source_and_destination() -> None:
    with pytest.raises(ValueError, match="must be different"):
        _resolve_platforms(
            _args(
                PipelineRoute.YOUTUBE_TO_TIKTOK,
                source_platform="tiktok",
                destination_platform="tiktok",
            )
        )


def test_tiktok_route_defaults_to_curated_search_discovery() -> None:
    args = _args(PipelineRoute.TIKTOK_TO_YOUTUBE)
    mode, targets = _resolve_discovery_targets(
        args,
        source_platform=Platform.TIKTOK,
    )

    assert mode == DiscoveryMode.SEARCH
    assert "tennis point of the match full rally" in targets


def test_tiktok_route_uses_explicit_account_profile_discovery() -> None:
    args = _args(
        PipelineRoute.TIKTOK_TO_YOUTUBE,
        accounts=["example_creator_l"],
    )

    mode, targets = _resolve_discovery_targets(
        args,
        source_platform=Platform.TIKTOK,
    )

    assert mode == DiscoveryMode.PROFILES
    assert targets == ["example_creator_l"]


def test_explicit_tiktok_search_rejects_accounts() -> None:
    args = _args(
        PipelineRoute.TIKTOK_TO_YOUTUBE,
        accounts=["example_creator_l"],
        discovery_mode=DiscoveryMode.SEARCH.value,
    )

    with pytest.raises(ValueError, match="cannot be combined"):
        _resolve_discovery_targets(
            args,
            source_platform=Platform.TIKTOK,
        )


def test_youtube_route_requires_profile_accounts() -> None:
    args = _args(PipelineRoute.YOUTUBE_TO_TIKTOK)
    with pytest.raises(ValueError, match="at least one"):
        _resolve_discovery_targets(
            args,
            source_platform=Platform.YOUTUBE_SHORTS,
        )


def test_youtube_route_can_use_broad_search_without_profiles() -> None:
    args = _args(PipelineRoute.YOUTUBE_TO_TIKTOK)
    args.broad_youtube_search = True

    mode, targets = _resolve_discovery_targets(
        args,
        source_platform=Platform.YOUTUBE_SHORTS,
    )

    assert mode == DiscoveryMode.PROFILES
    assert targets == []
    state = PipelineState(
        source_platform=Platform.YOUTUBE_SHORTS,
        destination_platform=Platform.TIKTOK,
        discovery_mode=mode,
        target_accounts=targets,
    )
    assert state.target_accounts == []


def test_broad_youtube_search_rejects_named_profiles() -> None:
    args = _args(PipelineRoute.YOUTUBE_TO_TIKTOK)
    args.accounts = ["example_creator_b"]
    args.broad_youtube_search = True

    with pytest.raises(ValueError, match="cannot be combined"):
        _resolve_discovery_targets(
            args,
            source_platform=Platform.YOUTUBE_SHORTS,
        )


def test_youtube_friendly_profile_names_resolve_to_real_handles() -> None:
    args = _args(PipelineRoute.YOUTUBE_TO_TIKTOK)
    args.accounts = ["example_creator_i", "Sinner AEP", "@example_creator_d"]
    mode, targets = _resolve_discovery_targets(
        args,
        source_platform=Platform.YOUTUBE_SHORTS,
    )

    assert mode == DiscoveryMode.PROFILES
    assert targets == ["example_creator_b", "example_creator_d"]


def test_preflight_only_is_an_explicit_non_execution_mode() -> None:
    args = parse_args(
        [
            "--accounts",
            "example_creator_b",
            "--preflight-only",
        ]
    )

    assert args.preflight_only is True
