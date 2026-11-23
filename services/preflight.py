"""Route-aware dependency checks that run before any paid discovery request."""

from __future__ import annotations

import importlib.util
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from pathlib import Path

import httpx

from config import Settings, get_settings, secret_value
from models import DiscoveryMode, PipelineState, Platform
from services.anthropic_key import (
    AnthropicKeyMissing,
    KeyBackend,
    KeyStoreUnavailable,
    env_file_names_forbidden_keys,
    forbidden_environment_names,
    read_api_key,
)
from services.api_spend import ApiSpendBlocked, ledger_from_settings
from services.oauth_tokens import (
    OAuthTokenError,
    OAuthTokenStore,
    TikTokOAuthCredentials,
    TikTokTokenRecord,
    YouTubeOAuthCredentials,
)
from services.publisher import (
    TikTokPublisher,
    YouTubeShortsPublisher,
    is_safe_visibility,
)
from services.youtube_performance import REQUIRED_YOUTUBE_PERFORMANCE_SCOPES
from services.rights_ledger import RightsLedger
from services.gpu_tunnel import GpuTunnelError, GpuTunnelService
from services.media_analysis import ocr_engine_unavailable_reason
from services.publisher_host import (
    PublisherHostError,
    record_host_at_start,
    verify_publisher_host,
)
from services.ytdlp_impersonation import (
    YtDlpImpersonationUnavailableError,
    require_impersonation_support,
)


YOUTUBE_UPLOAD_SCOPES = frozenset(
    {
        "youtube.upload",
        "https://www.googleapis.com/auth/youtube.upload",
    }
)
TIKTOK_PUBLISH_SCOPE = "video.publish"
TIKTOK_PUBLIC_QUERY_SCOPE = "video.list"
TIKTOK_REFRESH_WARNING_WINDOW = timedelta(days=14)


@dataclass(frozen=True)
class _NamedProfileProblems:
    """Named profiles in one tier that cannot legitimately be used on this route."""

    missing_allowlist: tuple[str, ...]
    missing_route: tuple[str, ...]


class PreflightService:
    """Validate only the services selected by the current mock/live route."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: httpx.AsyncClient | None = None,
        *,
        anthropic_key_backend: KeyBackend | None = None,
        env_file: Path | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._anthropic_key_backend = anthropic_key_backend
        configured_env_file = self.settings.model_config.get("env_file")
        self._env_file = env_file or Path(
            configured_env_file if isinstance(configured_env_file, str) else ".env"
        )
        self._client = client or httpx.AsyncClient(timeout=5.0)
        self._owns_client = client is None
        # Backups whose rights do not cover this route. Populated by validate()
        # so the caller can drop them from the tier instead of failing the run.
        self.unusable_backup_accounts: tuple[str, ...] = ()

    async def __aenter__(self) -> "PreflightService":
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def validate(self, state: PipelineState) -> list[str]:
        """Fail before discovery when a selected live dependency is unavailable."""

        if state.source_platform == state.destination_platform:
            raise ValueError("source and destination platforms must be different")

        checks: list[str] = []
        self.unusable_backup_accounts = ()
        # Runs on every route, mocked or not; it only ever raises.
        self._validate_no_anthropic_credentials_in_environment()
        if not self.settings.use_mock_scraper:
            # A live scrape downloads and renders real third-party footage
            # whatever the publisher route is, so named-profile rights follow
            # the scraper, not the publisher.
            checks.extend(self._validate_named_source_profiles(state))
            if self.settings.uses_local_youtube_discovery(state.source_platform):
                self._validate_local_youtube_discovery()
                checks.append("local YouTube discovery available")
            if self.settings.uses_local_tiktok_discovery(state.source_platform):
                self._validate_local_youtube_discovery()
                checks.append("local TikTok profile discovery available")
            if self.settings.source_analysis_enabled:
                unavailable = ocr_engine_unavailable_reason(self.settings)
                if unavailable is not None:
                    raise ValueError(unavailable)
                checks.append(
                    "creator-text OCR engine available "
                    f"({self.settings.source_creator_text_ocr_engine})"
                )
            if self.settings.discovery_may_use_paid_provider(state.source_platform):
                if secret_value(self.settings.scraper_api_key) is None:
                    raise ValueError("paid discovery requires SCRAPER_API_KEY")
                checks.append("paid scraper credentials present")

        if (
            self.settings.tiktok_download_impersonation_enabled
            and state.source_platform == Platform.TIKTOK
            and (not self.settings.use_mock_scraper or not self.settings.use_mock_renderer)
        ):
            try:
                require_impersonation_support()
            except YtDlpImpersonationUnavailableError as exc:
                raise ValueError(str(exc)) from None
            checks.append("TikTok browser impersonation available")

        text_llm_live = (
            not self.settings.use_mock_strategist or not self.settings.use_mock_optimizer
        )
        vision_live = (
            not self.settings.use_mock_renderer and self.settings.source_vision_enabled
        )
        if (text_llm_live and self.settings.llm_provider == "anthropic") or (
            vision_live and self.settings.source_vision_provider == "anthropic"
        ):
            checks.extend(self._validate_anthropic())

        if text_llm_live:
            await self._validate_llm()
            checks.append(f"{self.settings.llm_provider} text model available")

        if not self.settings.use_mock_renderer:
            self._validate_local_renderer()
            checks.append("local media and Remotion executables available")
            if self.settings.gpu_tunnel_enabled:
                tunnel = GpuTunnelService(self.settings)
                try:
                    await tunnel.ensure_running()
                except GpuTunnelError as exc:
                    raise ValueError(str(exc)) from None
                finally:
                    await tunnel.aclose()
                checks.append("private GPU SSH tunnel available")
            if (
                self.settings.source_vision_enabled
                and self.settings.source_vision_provider == "ollama"
            ):
                await self._validate_ollama_model(self.settings.source_vision_model)
                checks.append("local tennis vision model available")

        if not self.settings.use_mock_telegram:
            if (
                secret_value(self.settings.telegram_bot_token) is None
                or secret_value(self.settings.telegram_chat_id) is None
            ):
                raise ValueError("live approval requires Telegram bot token and chat id")
            if not self.settings.telegram_allowed_user_ids:
                raise ValueError("live approval requires an allowed Telegram reviewer")
            checks.append("Telegram approval configuration present")

        if not self.settings.use_mock_publisher:
            checks.append(self._validate_publisher_host())
            warning = self._validate_publisher(state)
            if state.destination_platform == Platform.YOUTUBE_SHORTS:
                await self._validate_youtube_destination_identity()
            if state.destination_platform == Platform.TIKTOK:
                await self._validate_tiktok_privacy_level()
            checks.append(f"live {state.destination_platform.value} publishing configured")
            if warning is not None:
                checks.append(warning)

        return checks or ["all selected services are mocked"]

    def _validate_named_source_profiles(self, state: PipelineState) -> list[str]:
        """Reject named profiles whose rights do not cover this exact route.

        Search discovery cannot know the originating account until results arrive,
        so it is still filtered in the Scout node. Named profile discovery is
        different: checking it here prevents a live provider request that could
        never produce a publishable asset.

        The two tiers fail differently on purpose. A PRIMARY without cover is
        fatal: the route cannot legitimately produce anything, so nothing should
        be scraped. A BACKUP is optional by construction, so one lapsed grant
        drops that account from the tier and is reported loudly; taking the
        whole route dark would strand fully-licensed primaries until somebody
        read the logs. Dropping does not weaken the rights gate - the Scout's
        per-video filter rejects those same sources, and a dropped backup is
        never scraped at all.
        """

        if state.discovery_mode != DiscoveryMode.PROFILES or not (
            state.target_accounts or state.backup_accounts
        ):
            return ["source profile rights deferred until discovered assets are known"]

        ledger = RightsLedger(self.settings.rights_ledger_path)
        primary_problems = self._unusable_named_profiles(state, state.target_accounts, ledger)
        if primary_problems.missing_allowlist:
            raise ValueError(
                "named source profile(s) are not in APPROVED_SOURCE_ACCOUNTS: "
                + ", ".join(primary_problems.missing_allowlist)
            )
        if primary_problems.missing_route:
            raise ValueError(
                "named source profile(s) lack an active rights grant for route "
                f"{state.source_platform.value} -> {state.destination_platform.value}: "
                + ", ".join(primary_problems.missing_route)
                + ". No discovery request was started."
            )

        backup_problems = self._unusable_named_profiles(state, state.backup_accounts, ledger)
        unusable = (*backup_problems.missing_allowlist, *backup_problems.missing_route)
        self.unusable_backup_accounts = unusable
        usable_backup_count = len(state.backup_accounts) - len(unusable)

        checks = [
            f"active rights cover {len(state.target_accounts)} primary source "
            f"profile(s) for {state.source_platform.value} -> "
            f"{state.destination_platform.value}"
        ]
        if state.backup_accounts:
            checks.append(
                f"{usable_backup_count} of {len(state.backup_accounts)} backup "
                "source profile(s) hold active rights for this route"
            )
        if unusable:
            detail = []
            if backup_problems.missing_allowlist:
                detail.append(
                    "not in APPROVED_SOURCE_ACCOUNTS: "
                    + ", ".join(backup_problems.missing_allowlist)
                )
            if backup_problems.missing_route:
                detail.append(
                    "no active rights grant for this route: "
                    + ", ".join(backup_problems.missing_route)
                )
            checks.append(
                f"WARNING: dropped {len(unusable)} unusable backup source "
                "profile(s) from this run; the primary tier is unaffected. "
                + "; ".join(detail)
            )
        return checks

    def _unusable_named_profiles(
        self,
        state: PipelineState,
        accounts: list[str],
        ledger: RightsLedger,
    ) -> "_NamedProfileProblems":
        """Split one tier's handles into allowlist misses and route-rights misses."""

        missing_allowlist: set[str] = set()
        missing_route: set[str] = set()
        for account in accounts:
            normalized = account.casefold().lstrip("@")
            if normalized not in self.settings.approved_source_accounts:
                missing_allowlist.add(normalized)
                continue
            if (
                ledger.active_grant_for(
                    source_account=normalized,
                    source_platform=state.source_platform,
                    destination_platform=state.destination_platform,
                    destination_territory=self.settings.destination_territory,
                )
                is None
            ):
                missing_route.add(normalized)
        return _NamedProfileProblems(
            missing_allowlist=tuple(sorted(missing_allowlist)),
            missing_route=tuple(sorted(missing_route)),
        )

    def _validate_publisher_host(self) -> str:
        """Refuse a live cycle on a machine that is not the recorded publisher.

        A missing record is claimed for this machine, which is how an existing
        single-host install starts using the guard. Restored state names the
        machine it came from, so a second host stops here until an operator
        claims it deliberately.
        """

        record_host_at_start(self.settings.publisher_host_record_path)
        try:
            overridden = verify_publisher_host(self.settings)
        except PublisherHostError as exc:
            raise ValueError(f"publisher-host guard: {exc}") from None
        if overridden:
            return (
                "WARNING: PUBLISHER_HOST_GUARD_OVERRIDE lets this machine publish "
                "although the publisher-host record names another machine"
            )
        return "this machine is the recorded publisher"

    @staticmethod
    def _validate_local_youtube_discovery() -> None:
        """Require the pinned local extractor before entering live discovery."""

        if importlib.util.find_spec("yt_dlp") is None:
            raise ValueError("local YouTube discovery requires the yt-dlp package")

    async def _validate_llm(self) -> None:
        if self.settings.llm_provider == "openai":
            if secret_value(self.settings.openai_api_key) is None:
                raise ValueError("live OpenAI text generation requires OPENAI_API_KEY")
            return
        if self.settings.llm_provider == "anthropic":
            # Key and budget were checked once in _validate_anthropic.
            return
        await self._validate_ollama_model(self.settings.ollama_model)

    def _validate_no_anthropic_credentials_in_environment(self) -> None:
        """Refuse an Anthropic credential in the environment or in .env.

        Both are readable by every tool working in any worktree, because .env
        is symlinked into each one. Only variable names are inspected.
        """

        in_process = forbidden_environment_names()
        if in_process:
            raise ValueError(
                "Anthropic credential variables must not be set in the process "
                "environment: " + ", ".join(in_process)
            )
        in_file = env_file_names_forbidden_keys(self._env_file)
        if in_file:
            raise ValueError(
                f"Anthropic credential variables must not be set in {self._env_file}: "
                + ", ".join(in_file)
                + "; store the key with manage_anthropic_key.py set and revoke the old one"
            )

    def _validate_anthropic(self) -> list[str]:
        try:
            key = read_api_key(self._anthropic_key_backend)
        except (AnthropicKeyMissing, KeyStoreUnavailable) as exc:
            raise ValueError(str(exc)) from None
        del key
        try:
            headroom = ledger_from_settings(self.settings).run_headroom()
        except ApiSpendBlocked as exc:
            raise ValueError(str(exc)) from None
        needed = self.settings.anthropic_run_budget_usd
        if headroom < needed:
            raise ValueError(
                "api_budget_exhausted: Claude API headroom "
                f"${headroom} is below one run's ${needed} ceiling"
            )
        return [
            "Anthropic API key present in the key store",
            f"Claude API budget headroom ${headroom} covers one run",
        ]

    async def _validate_ollama_model(self, model_name: str) -> None:
        url = f"{str(self.settings.ollama_base_url).rstrip('/')}/api/tags"
        try:
            response = await self._client.get(url)
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ValueError("local Ollama server is unavailable") from exc
        models = payload.get("models") if isinstance(payload, dict) else None
        available = {
            str(item.get("name") or item.get("model"))
            for item in models or []
            if isinstance(item, dict)
        }
        if model_name not in available:
            raise ValueError(f"required local Ollama model is not installed: {model_name}")

    def _validate_local_renderer(self) -> None:
        for executable in (
            self.settings.remotion_node_bin,
            self.settings.ffmpeg_bin,
            self.settings.ffprobe_bin,
        ):
            if shutil.which(executable) is None:
                raise ValueError(f"required local executable is unavailable: {executable}")
        project_dir = self.settings.remotion_project_dir.resolve()
        required_paths = (
            project_dir / "package.json",
            project_dir / "scripts" / "renderEdit.mjs",
            project_dir / "src" / "index.ts",
        )
        if any(not path.is_file() for path in required_paths):
            raise ValueError("Remotion project files are incomplete")

    def _validate_publisher(self, state: PipelineState) -> str | None:
        """Validate live publishing and return an optional operator warning."""

        if not self.settings.source_rights_confirmed:
            raise ValueError("live publishing requires SOURCE_RIGHTS_CONFIRMED=true")
        if not RightsLedger(self.settings.rights_ledger_path).has_any_active_route_grant(
            source_platform=state.source_platform,
            destination_platform=state.destination_platform,
            destination_territory=self.settings.destination_territory,
        ):
            raise ValueError(
                "live publishing requires an active permission record for this route"
            )
        platform = state.destination_platform
        if not is_safe_visibility(self.settings, platform) and not self.settings.allow_public_posts:
            raise ValueError(
                "live publishing requires ALLOW_PUBLIC_POSTS=true for public visibility"
            )
        if platform == Platform.YOUTUBE_SHORTS:
            if (
                not is_safe_visibility(self.settings, platform)
                and self.settings.environment != "production"
            ):
                raise ValueError(
                    "public publishing requires ENVIRONMENT=production before discovery"
                )
            if not self.settings.youtube_expected_channel_id:
                raise ValueError(
                    "live YouTube publishing requires YOUTUBE_EXPECTED_CHANNEL_ID"
                )
            if not self._provider_token_ready("youtube"):
                raise ValueError(
                    "live YouTube publishing requires YOUTUBE_ACCESS_TOKEN or a "
                    "bootstrapped OAuth refresh token"
                )
            return None
        if not self.settings.tiktok_publish_enabled:
            raise ValueError("live TikTok publishing requires TIKTOK_PUBLISH_ENABLED=true")
        if not self.settings.tiktok_draft_route_enabled:
            raise ValueError(
                "TikTok Direct Post is disabled for this cross-platform "
                "repurposing route; use the verified Inbox handoff or build a "
                "separate creator-original publishing product"
            )
        if not self._provider_token_ready("tiktok"):
            raise ValueError(
                "live TikTok publishing requires TIKTOK_ACCESS_TOKEN or a "
                "bootstrapped OAuth refresh token"
            )
        return self._tiktok_refresh_window()

    def _tiktok_refresh_window(self) -> str | None:
        """Fail on an expired TikTok refresh token and warn before it expires.

        TikTok refresh tokens rotate only when they are used, so an idle
        destination can pass its refresh window unnoticed and then fail deep
        inside a cycle that has already paid for discovery and rendering. The
        expiry test uses the same skew as the refresh-time check in
        services/oauth_tokens.py so the two never disagree.
        """

        if not self.settings.oauth_refresh_enabled:
            return None
        record = OAuthTokenStore(self.settings.oauth_token_store_path).load("tiktok")
        if not isinstance(record, TikTokTokenRecord) or record.refresh_expires_at is None:
            return None
        remaining = record.refresh_expires_at - datetime.now(timezone.utc)
        if remaining <= timedelta(seconds=self.settings.oauth_expiry_skew_seconds):
            raise ValueError(
                "the TikTok OAuth refresh token has expired; re-run authorize_tiktok.py"
            )
        if remaining <= TIKTOK_REFRESH_WARNING_WINDOW:
            return (
                f"WARNING: the TikTok OAuth refresh token expires in {remaining.days} day(s); "
                "re-run authorize_tiktok.py before then"
            )
        return None

    def _provider_token_ready(self, provider: str) -> bool:
        """Local (no-network) check that a usable access-token path is configured."""
        if self.settings.oauth_refresh_enabled:
            record = OAuthTokenStore(self.settings.oauth_token_store_path).load(provider)
            if record is None or not record.refresh_token:
                raise ValueError(
                    f"OAUTH_REFRESH_ENABLED is set but no {provider} refresh token is bootstrapped"
                )
            self._validate_refresh_record_scopes(provider, record.scopes)
            creds_cls = (
                YouTubeOAuthCredentials if provider == "youtube" else TikTokOAuthCredentials
            )
            try:
                if provider == "tiktok":
                    TikTokOAuthCredentials.from_settings(self.settings)
                else:
                    YouTubeOAuthCredentials.from_settings(self.settings)
            except OAuthTokenError as exc:
                raise ValueError(str(exc)) from None
            return True
        static = (
            self.settings.youtube_access_token
            if provider == "youtube"
            else self.settings.tiktok_access_token
        )
        # bool(SecretStr("")) is True, so an emptiness test is what keeps a blank
        # access token from reading as a configured one.
        return secret_value(static) is not None

    async def _validate_tiktok_privacy_level(self) -> None:
        """Reject a configured privacy level this account cannot post at.

        This is a pure configuration test against the account's current
        permissions, so it belongs before discovery: the same check inside
        publication_options_node only fires after a full cycle has already been
        scouted, rendered, and paid for. The per-run duration assertion stays in
        the graph because it needs state.active_brief.
        """

        async with TikTokPublisher(
            settings=self.settings,
            client=self._client,
        ) as publisher:
            creator_options = await publisher.fetch_creator_options()
        if self.settings.tiktok_privacy_level not in creator_options.privacy_level_options:
            raise ValueError(
                "configured TikTok privacy level is unavailable for this account"
            )

    async def _validate_youtube_destination_identity(self) -> None:
        """Verify the OAuth token's channel before discovery or rendering starts."""

        async with YouTubeShortsPublisher(
            settings=self.settings,
            client=self._client,
        ) as publisher:
            await publisher.fetch_channel_identity()

    def _validate_refresh_record_scopes(
        self,
        provider: str,
        scopes: tuple[str, ...],
    ) -> None:
        """Fail on known-incomplete grants while allowing legacy scope-less records."""

        if not scopes:
            return
        granted = {scope.casefold() for scope in scopes}
        if provider == "youtube":
            if granted.isdisjoint(scope.casefold() for scope in YOUTUBE_UPLOAD_SCOPES):
                raise ValueError("YouTube OAuth refresh record lacks youtube.upload scope")
            if self.settings.youtube_performance_enabled:
                missing = {
                    scope
                    for scope in REQUIRED_YOUTUBE_PERFORMANCE_SCOPES
                    if scope.casefold() not in granted
                }
                if missing:
                    raise ValueError(
                        "YouTube OAuth refresh record lacks performance scope(s): "
                        + ", ".join(sorted(missing))
                    )
            return
        required = {TIKTOK_PUBLISH_SCOPE}
        if self.settings.tiktok_privacy_level != "SELF_ONLY":
            required.add(TIKTOK_PUBLIC_QUERY_SCOPE)
        missing = required - granted
        if missing:
            raise ValueError(
                "TikTok OAuth refresh record lacks required scope(s): "
                + ", ".join(sorted(missing))
            )
