"""Environment-backed configuration for external service wrappers."""

from __future__ import annotations

import logging
import math
import re
from datetime import datetime, time as datetime_time, timezone
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    Field,
    HttpUrl,
    SecretStr,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from models import (
    MAX_TARGET_RENDER_SECONDS,
    MIN_TARGET_RENDER_SECONDS,
    PREFERRED_TARGET_RENDER_SECONDS,
    RENDER_DURATION_TOLERANCE_SECONDS,
    PipelineRoute,
    Platform,
    RenderProvider,
    TikTokPrivacyLevel,
)
from services.tennis_calendar import normalize_tournament_name

logger = logging.getLogger(__name__)

_SETTINGS_SHAPED_ENV_KEY = re.compile(r"[A-Z][A-Z0-9_]*")
# Same handle rule as the scraper. A secUid is TikTok's base64url user key and
# always begins with this fixed prefix.
TIKTOK_SEC_UID_HANDLE_PATTERN = re.compile(r"[a-z0-9._-]{1,100}")
TIKTOK_SEC_UID_PATTERN = re.compile(r"MS4wLjABAAAA[A-Za-z0-9_-]{20,160}")
SCHEDULER_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
_DOCUMENTED_PASSTHROUGH_ENV_KEYS = frozenset(
    {
        # Read by the metadata engine directly, never through Settings.
        "YOUTUBE_API_KEY",
        "TIKTOK_OPEN_ID",
        "TIKTOK_REFRESH_EXPIRES_AT",
        "TIKTOK_REFRESH_EXPIRES_IN",
        "TIKTOK_REFRESH_TOKEN",
        "TIKTOK_SCOPES",
        "TIKTOK_TOKEN_EXPIRES_AT",
        "TIKTOK_TOKEN_EXPIRES_IN",
        "TIKTOK_TOKEN_TYPE",
        "TIKTOK_TOKEN_URL",
        "YOUTUBE_CLIENT_ID",
        "YOUTUBE_REFRESH_TOKEN",
        "YOUTUBE_SCOPES",
        "YOUTUBE_TOKEN_EXPIRES_AT",
        "YOUTUBE_TOKEN_EXPIRES_IN",
        "YOUTUBE_TOKEN_TYPE",
        "YOUTUBE_TOKEN_URL",
    }
)


class Settings(BaseSettings):
    """Application settings loaded from environment variables or a local .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    mock_mode: bool = Field(
        default=True,
        description="When true, external side-effecting API calls return mock results.",
    )
    mock_scraper: bool | None = Field(
        default=None,
        description="Override mock behavior for the scraping service.",
    )
    mock_strategist: bool | None = Field(
        default=None,
        description="Override mock behavior for the strategist LLM agent.",
    )
    mock_renderer: bool | None = Field(
        default=None,
        description="Override mock behavior for the video rendering service.",
    )
    mock_telegram: bool | None = Field(
        default=None,
        description="Override mock behavior for the Telegram approval service.",
    )
    mock_optimizer: bool | None = Field(
        default=None,
        description="Override mock behavior for the optimizer LLM agent.",
    )
    mock_publisher: bool | None = Field(
        default=None,
        description="Override mock behavior for publishing services.",
    )
    environment: Literal["development", "staging", "production"] = Field(
        default="development",
        description="Runtime environment used for safety validation.",
    )
    audit_enabled: bool = Field(
        default=True,
        description="When true, write local JSONL audit events and latest state files.",
    )
    audit_runs_dir: Path = Field(
        default=Path("runs"),
        description="Directory where per-thread audit artifacts are written.",
    )
    operations_dashboard_enabled: bool = Field(
        default=False,
        description="Run the read-only operations dashboard on loopback.",
    )
    operations_dashboard_port: int = Field(
        default=8787,
        ge=1024,
        le=65535,
        description="Loopback TCP port for the local operations dashboard.",
    )
    audit_include_state_snapshots: bool = Field(
        default=False,
        description="Include a full state copy in every JSONL event in addition to latest_state.json.",
    )
    audit_max_event_bytes: int = Field(
        default=64 * 1024,
        ge=4 * 1024,
        le=1024 * 1024,
        description="Maximum serialized size of one redacted audit event.",
    )
    audit_max_file_bytes: int = Field(
        default=10 * 1024 * 1024,
        ge=64 * 1024,
        description="Maximum JSONL event-file size before local rotation.",
    )
    audit_retention_days: int = Field(
        default=30,
        ge=1,
        le=3650,
        description="Age after which run artifact directories may be pruned at startup.",
    )
    audit_stale_run_grace_seconds: int = Field(
        default=3_600,
        ge=300,
        le=7 * 24 * 60 * 60,
        description=(
            "Age after which a non-terminal audit run without a live worker is "
            "reconciled to failed."
        ),
    )
    publish_ledger_path: Path = Field(
        default=Path("runs/publish_ledger.sqlite"),
        description="Private SQLite ledger used for atomic publish and source deduplication claims.",
    )
    publish_claim_stale_seconds: int = Field(
        default=3_600,
        ge=60,
        le=86_400,
        description="Age after which an in-progress publish claim left behind by a killed "
        "worker may be recovered instead of blocking the source forever.",
    )
    rights_ledger_path: Path = Field(
        default=Path("runs/rights_ledger.sqlite"),
        description="Private SQLite ledger containing documented source reuse permissions.",
    )
    publisher_host_record_path: Path = Field(
        default=Path("runs/publisher-host.json"),
        description=(
            "Private record naming the one machine allowed to publish from this "
            "state. Live publishing fails closed when it is missing, unreadable, "
            "released, or names another machine."
        ),
    )
    publisher_host_guard_override: bool = Field(
        default=False,
        description=(
            "Let this machine publish even though the publisher-host record names "
            "another machine. Leave off; transfer ownership with "
            "manage_publisher_host.py claim instead."
        ),
    )
    rights_outreach_ledger_path: Path = Field(
        default=Path("runs/rights_outreach.sqlite"),
        description=(
            "Private SQLite tracker for permission outreach; records here never "
            "authorize publication."
        ),
    )
    quality_benchmark_path: Path = Field(
        default=Path("runs/quality_reviews.sqlite"),
        description="Private local database of human-reviewed quality calibration examples.",
    )
    reviewer_feedback_path: Path = Field(
        default=Path("runs/reviewer_feedback.sqlite"),
        description="Private SQLite database of Telegram render-review feedback.",
    )
    reviewer_feedback_max_examples: int = Field(
        default=1_000,
        ge=10,
        le=100_000,
        description="Maximum number of Telegram review records retained for learning.",
    )
    reviewer_feedback_retention_days: int = Field(
        default=365,
        ge=1,
        le=3650,
        description="Maximum age of locally retained Telegram review feedback.",
    )
    telegram_review_registry_path: Path = Field(
        default=Path("runs/telegram_reviews.sqlite"),
        description="Private SQLite mapping of Telegram review messages to renders.",
    )
    telegram_rejected_source_lookback_days: int = Field(
        default=365,
        ge=1,
        le=3650,
        description=(
            "How far back discovery honours a Telegram rejection. A source clip "
            "whose latest review in this window was a no is never offered again "
            "on that route; revisions inside the run that was rejected still run."
        ),
    )
    telegram_notification_state_path: Path = Field(
        default=Path("runs/telegram_notifications.sqlite"),
        description=(
            "Private SQLite state used to group repeated Telegram operational alerts."
        ),
    )
    telegram_notification_group_window_seconds: int = Field(
        default=3_600,
        ge=60,
        le=86_400,
        description=(
            "Window in which identical Telegram alerts update one message instead "
            "of sending another."
        ),
    )
    preflight_enabled: bool = Field(
        default=True,
        description="Validate the selected route and live dependencies before discovery starts.",
    )
    run_budget_enabled: bool = Field(
        default=True,
        description="Enforce the shared daily credit ceiling on direct run_pipeline.py runs.",
    )
    run_budget_path: Path = Field(
        default=Path("runs/run_budget.sqlite"),
        description="Shared SQLite budget ledger enforced by run_pipeline.py and scheduler.py.",
    )
    run_budget_max_daily_scraper_usd: Decimal = Field(
        default=Decimal("1.00"), ge=Decimal("0"),
        description="Hard per-UTC-day paid scraper charge ceiling across all runs.",
    )
    run_budget_max_daily_scraper_runs: int = Field(
        default=20, ge=0,
        description="Hard per-UTC-day paid scraper run-count ceiling across all runs.",
    )
    run_budget_max_daily_renders: int = Field(
        default=10, ge=0,
        description="Hard per-UTC-day live render ceiling across all runs.",
    )
    run_budget_max_daily_publish_attempts: int = Field(
        default=10, ge=0,
        description="Hard per-UTC-day publish-attempt ceiling across all runs.",
    )
    revision_max_rounds: int = Field(
        default=2, ge=0, le=5,
        description=(
            "Revision rounds one review may request before a rejection becomes "
            "terminal. Each rendering round also consumes one render from the "
            "daily ceiling. Zero disables the revision loop entirely and "
            "restores plain terminal rejection."
        ),
    )
    scheduler_runs_per_day: int = Field(
        default=1,
        ge=1,
        le=2,
        description="Discovery cycles the scheduler runs per UTC day (once or twice daily).",
    )
    scheduler_youtube_daily_post_goal_enabled: bool = Field(
        default=False,
        description=(
            "For a local-discovery route targeting YouTube Shorts, keep retrying "
            "inside the posting window until one successful daily post is recorded."
        ),
    )
    scheduler_tiktok_daily_post_goal_enabled: bool = Field(
        default=False,
        description=(
            "For a local-discovery route targeting TikTok, keep retrying inside "
            "the posting window until one successful public daily post is recorded."
        ),
    )
    weekly_digest_youtube_daily_target: int = Field(
        default=1,
        ge=0,
        le=20,
        description=(
            "Daily YouTube publication target shown in the weekly digest. Set to "
            "zero when no scheduled route targets YouTube."
        ),
    )
    weekly_digest_tiktok_daily_target: int = Field(
        default=0,
        ge=0,
        le=20,
        description=(
            "Daily TikTok publication target shown in the weekly digest. The "
            "supported deployment currently has no scheduled TikTok destination, "
            "so zero avoids reporting inactive days as missed posts."
        ),
    )
    supervisor_no_candidate_backoff_enabled: bool = Field(
        default=True,
        description=(
            "Exponentially slow repeated no-candidate cycles while preserving the "
            "daily publication goal and resetting immediately after another outcome."
        ),
    )
    supervisor_no_candidate_max_backoff_seconds: int = Field(
        default=2 * 60 * 60,
        ge=15 * 60,
        le=12 * 60 * 60,
        description=(
            "Maximum supervisor delay after consecutive no-candidate discovery cycles."
        ),
    )
    candidate_queue_enabled: bool = Field(
        default=False,
        description=(
            "Queue digest-bound human-approved renders for publication inside the "
            "audience window instead of publishing immediately after review."
        ),
    )
    candidate_queue_path: Path = Field(
        default=Path("runs/candidate_queue.sqlite"),
        description="Private SQLite queue for approved primary and backup candidates.",
    )
    candidate_queue_target_depth: int = Field(
        default=2,
        ge=1,
        le=5,
        description="Approved candidates retained per destination, including one backup.",
    )
    source_supply_healthy_source_target: int = Field(
        default=3,
        ge=1,
        le=20,
        description="Minimum healthy rights-cleared sources maintained for discovery resilience.",
    )
    original_analysis_workspace_root: Path = Field(
        default=Path("runs/original-analysis"),
        description="Private operator-owned workspaces for original-analysis canaries.",
    )
    original_analysis_canary_target: int = Field(
        default=10,
        ge=1,
        le=100,
        description="Human-approved private canaries required before wider rollout review.",
    )
    candidate_queue_retention_days: int = Field(
        default=7,
        ge=1,
        le=365,
        description="Maximum age of an unused approved candidate.",
    )
    candidate_preparation_window_start: datetime_time = Field(
        default=datetime_time(hour=9),
        description="Inclusive local time when candidate discovery and rendering may begin.",
    )
    source_registry_enabled: bool = Field(
        default=False,
        description=(
            "Resolve scheduled named sources from a protected health registry "
            "without changing rights authorization."
        ),
    )
    source_registry_path: Path = Field(
        default=Path("runs/source_registry.sqlite"),
        description="Private SQLite source-health registry.",
    )
    source_registry_probe_interval_seconds: int = Field(
        default=6 * 60 * 60,
        ge=10 * 60,
        le=7 * 24 * 60 * 60,
        description="Minimum interval between free health probes of a source profile.",
    )
    source_registry_unavailable_retry_seconds: int = Field(
        default=6 * 60 * 60,
        ge=10 * 60,
        le=7 * 24 * 60 * 60,
        description="Initial backoff after a source profile cannot be retrieved.",
    )
    source_registry_blocked_retry_seconds: int = Field(
        default=60 * 60,
        ge=15 * 60,
        le=24 * 60 * 60,
        description=(
            "Flat backoff after TikTok returns no profile data to this host, as it "
            "does when it bot-checks a datacenter IP, and after a provider fault "
            "or probe timeout. It does not double, because these are about the "
            "host or provider and clear on their own."
        ),
    )
    source_registry_irrelevant_retry_seconds: int = Field(
        default=24 * 60 * 60,
        ge=60 * 60,
        le=30 * 24 * 60 * 60,
        description="Backoff after a profile returns no tennis candidates.",
    )
    source_registry_starvation_probe_interval_seconds: int = Field(
        default=60 * 60,
        ge=15 * 60,
        le=24 * 60 * 60,
        description=(
            "Minimum age before one cooled-down rights-cleared profile may be "
            "re-probed when the approved candidate queue is below target."
        ),
    )
    source_registry_starvation_probe_limit: int = Field(
        default=1,
        ge=1,
        le=5,
        description=(
            "Maximum extra free profile probes in one queue-starvation recovery cycle."
        ),
    )
    source_prospect_refresh_enabled: bool = Field(
        default=True,
        description=(
            "Refresh the isolated metadata-only TikTok prospect pool "
            "from the unattended supervisor."
        ),
    )
    source_prospect_accounts: Annotated[frozenset[str], NoDecode] = Field(
        default_factory=frozenset,
        description=(
            "Public TikTok handles, comma-separated, to watch as possible GTA 6 "
            "sources. Watching never grants rights: a relevant one only "
            "triggers a notice to ask its creator. Empty watches nothing."
        ),
    )
    source_prospect_refresh_interval_seconds: int = Field(
        default=24 * 60 * 60,
        ge=6 * 60 * 60,
        le=30 * 24 * 60 * 60,
        description="Minimum interval between free metadata probes per prospect.",
    )
    source_prospect_alerts_enabled: bool = Field(
        default=True,
        description=(
            "Send bounded Telegram notices for newly relevant blocked prospects "
            "and newly promoted rights-cleared sources."
        ),
    )
    resource_preflight_enabled: bool = Field(
        default=True,
        description=(
            "Skip a cycle when the machine cannot finish one. The expensive "
            "stages die at the last step under load - three renders were lost "
            "that way on 2026-08-17, each about twenty minutes in - and this "
            "notices before anything is spent."
        ),
    )
    resource_min_free_disk_gb: float = Field(
        default=8.0,
        ge=0.0,
        description=(
            "Free space a render needs for ffmpeg and Remotion scratch files "
            "before a cycle may start."
        ),
    )
    resource_max_load_per_core: float = Field(
        default=4.0,
        gt=0.0,
        description=(
            "One-minute load average per core above which a cycle is skipped. A "
            "floor, not a scheduler: set where a cycle is hopeless rather than "
            "merely slow, because a stricter gate on a shared desktop would stop "
            "the pipeline for most of the working day."
        ),
    )
    scheduler_pause_on_battery: bool = Field(
        default=True,
        description=(
            "Skip cycles while the machine draws from battery power. Every "
            "render attempted on battery on 2026-09-01/02 timed out throttled, "
            "each discarding a discovered candidate. Disable for a deliberate "
            "unplugged run; non-darwin hosts and failed probes never pause."
        ),
    )
    scheduler_posting_window_enabled: bool = Field(
        default=False,
        description=(
            "Run scheduled discovery only during the configured audience-activity "
            "window; local checks outside the window remain free."
        ),
    )
    scheduler_timezone: str = Field(
        default="UTC",
        min_length=1,
        max_length=64,
        description=(
            "IANA timezone used for the audience-activity window, including "
            "daylight-saving transitions."
        ),
    )
    scheduler_timezone_after_transition: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description=(
            "Optional IANA timezone activated at "
            "SCHEDULER_TIMEZONE_TRANSITION_AT."
        ),
    )
    scheduler_timezone_transition_at: datetime | None = Field(
        default=None,
        description=(
            "Aware instant when scheduled operations switch to the configured "
            "post-transition timezone."
        ),
    )
    scheduler_posting_window_start: datetime_time = Field(
        default=datetime_time(hour=17),
        description="Inclusive local start of the audience-activity window.",
    )
    scheduler_posting_window_end: datetime_time = Field(
        default=datetime_time(hour=20),
        description="Exclusive local end of the audience-activity window.",
    )
    scheduler_posting_windows_by_weekday: dict[
        str,
        tuple[datetime_time, datetime_time],
    ] = Field(
        default_factory=dict,
        description=(
            "Optional local start/end windows keyed by mon..sun. A missing day "
            "uses SCHEDULER_POSTING_WINDOW_START/END."
        ),
    )
    max_daily_posts_per_destination: int = Field(
        default=2,
        ge=0,
        description="Per-destination daily post cap; 0 disables the scheduler frequency pre-gate.",
    )
    openai_api_key: SecretStr | None = Field(
        default=None,
        description="OpenAI API key used by LangChain OpenAI clients.",
    )
    llm_provider: Literal["openai", "ollama", "anthropic"] = Field(
        default="openai",
        description="LLM backend used for live strategist and optimizer agents.",
    )
    metadata_writer_claude_routes: Annotated[frozenset[PipelineRoute], NoDecode] = Field(
        default_factory=frozenset,
        description=(
            "Comma-separated routes whose YouTube Shorts metadata the metadata "
            "engine's playbook-driven Claude writer drafts, through the pipeline's "
            "Claude adapter (stored key, shared spend ledger). It falls back to the "
            "optimizer's own LLM_PROVIDER path on any failure. Empty keeps every "
            "route on the optimizer. Only routes that publish to YouTube qualify; "
            "TikTok metadata never uses the engine."
        ),
    )
    # YouTube Shorts formatting rules (services/youtube_metadata_rules.py).
    # Each defaults to on, which is the pipeline's behaviour before the flags.
    youtube_rule_title_pattern: bool = Field(
        default=True,
        description="Force YouTube titles to 4-5 words ending in a fire emoji.",
    )
    youtube_rule_two_line_description: bool = Field(
        default=True,
        description="Force the YouTube description to exactly two lines.",
    )
    youtube_rule_no_questions: bool = Field(
        default=True,
        description="Strip question marks from YouTube titles and question lines from descriptions.",
    )
    youtube_rule_reach_expansion: bool = Field(
        default=True,
        description="Rebuild YouTube hashtags and tags around grounded names for reach.",
    )
    metadata_engine_config_path: Path = Field(
        default=Path("config/sources.yaml"),
        description="Metadata engine YAML config (seed channels, models, quota).",
    )
    openai_model: str = Field(
        default="gpt-4o-mini",
        description="OpenAI model used for live strategist and optimizer canaries.",
    )
    openai_temperature: float = Field(
        default=0.2,
        ge=0,
        le=2,
        description="Sampling temperature for live strategist and optimizer calls.",
    )
    ollama_model: str = Field(
        default="qwen2.5:7b",
        description="Local Ollama model used when LLM_PROVIDER=ollama.",
    )
    ollama_base_url: HttpUrl = Field(
        default="http://localhost:11434",
        description="Base URL for the local Ollama server.",
    )
    ollama_request_timeout_seconds: float = Field(
        default=300.0,
        gt=0,
        description=(
            "Read/connect/write deadline for strategist and optimizer requests to "
            "the local Ollama server. This bounds a server that stops producing "
            "without closing its response."
        ),
    )
    anthropic_text_model: str = Field(
        default="claude-sonnet-5-5",
        description="Claude model for the strategist and metadata optimizer.",
    )
    anthropic_text_effort: Literal["low", "medium", "high", "xhigh", "max"] = Field(
        default="low",
        description="Effort for the first strategist and optimizer attempt.",
    )
    anthropic_text_repair_effort: Literal["low", "medium", "high", "xhigh", "max"] = Field(
        default="high",
        description="Effort for the optimizer's one-time repair retry.",
    )
    anthropic_text_max_tokens: int = Field(
        default=8000,
        ge=256,
        le=32000,
        description=(
            "max_tokens for text calls. Thinking counts toward it and is billed "
            "as output, so it also bounds each call's worst-case cost."
        ),
    )
    anthropic_vision_model: str = Field(
        default="claude-haiku-5-5",
        description="Claude model for the source vision gate.",
    )
    anthropic_vision_effort: Literal["low", "medium", "high", "xhigh", "max"] = Field(
        default="low",
        description="Effort for the source vision gate.",
    )
    anthropic_vision_max_tokens: int = Field(
        default=2000,
        ge=256,
        le=16000,
        description="max_tokens for one vision request, thinking included.",
    )
    anthropic_vision_frame_count: int | None = Field(
        default=None,
        ge=4,
        le=16,
        description=(
            "Frames Claude sees per assessed window, tiled four to a contact "
            "sheet. Unset keeps SOURCE_VISION_FRAME_COUNT. Ignored for Ollama."
        ),
    )
    anthropic_vision_reassess_only_when_contradicted: bool = Field(
        default=False,
        description=(
            "Ask Claude for a second assessment only when its first one "
            "contradicts its own summary, not merely because it saw no shot "
            "exchange. The second pass was built for Ollama. Ignored for Ollama."
        ),
    )
    anthropic_vision_contact_sheet_wording: bool = Field(
        default=False,
        description=(
            "Tell Claude that the panel grid is our contact sheet, not a "
            "split-screen edit, and that a broadcast close-up is not a crop "
            "defect. Ignored for Ollama."
        ),
    )
    anthropic_request_timeout_seconds: float = Field(
        default=120.0,
        gt=0,
        le=600,
        description="Deadline for one Claude API request. The SDK does not retry.",
    )
    anthropic_prompt_cache_enabled: bool = Field(
        default=True,
        description=(
            "Mark the byte-stable text system prompt for 5-minute prompt caching. "
            "Prompts under the model's minimum cacheable length are not cached."
        ),
    )
    review_second_opinion_enabled: bool = Field(
        default=False,
        description=(
            "Before each Telegram review, ask ANTHROPIC_VISION_MODEL whether the "
            "render shows creator captions, a foreign watermark or a mid-rally "
            "ending, and send its fixed-wording answer beside the review. "
            "Advisory only: it never approves, rejects or delays a review, and "
            "any failure sends the review without it. Each note is one capped "
            "Claude request on the API spend ledger."
        ),
    )
    review_second_opinion_frame_count: int = Field(
        default=6,
        ge=3,
        le=12,
        description="Frames of the render the second opinion looks at.",
    )
    review_second_opinion_timeout_seconds: float = Field(
        default=90.0,
        gt=0,
        le=300,
        description=(
            "Longest the second opinion may hold up a review before it is "
            "skipped and the review goes out without it."
        ),
    )
    performance_review_enabled: bool = Field(
        default=False,
        description=(
            "Weekly Claude review of published Shorts and Telegram rejects: it "
            "diagnoses what the evidence supports and proposes at most three "
            "changes for the operator to approve. It never edits settings, "
            "routes, or code. While YOUTUBE_DERIVED_METRICS_COMPLIANCE_ACCEPTED "
            "is false it reads raw counts and first-party facts only and rates "
            "no video. Each review is one capped Claude request on the API "
            "spend ledger."
        ),
    )
    performance_review_ledger_path: Path = Field(
        default=Path("runs/performance_review.sqlite"),
        description="Private SQLite store for performance reviews and proposals.",
    )
    performance_review_effort: Literal["low", "medium", "high", "xhigh", "max"] = Field(
        default="medium",
        description="Effort for the performance review request.",
    )
    performance_review_lookback_days: int = Field(
        default=30,
        ge=7,
        le=30,
        description=(
            "Days of posts and reviews a performance review reads. Capped at the "
            "30-day window raw YouTube statistics may be kept for."
        ),
    )
    performance_review_max_videos: int = Field(
        default=8,
        ge=1,
        le=12,
        description="Most recent posts a single performance review diagnoses.",
    )
    performance_review_timeout_seconds: float = Field(
        default=180.0,
        gt=0,
        le=600,
        description="Longest one performance review request may run.",
    )
    anthropic_monthly_budget_usd: Decimal = Field(
        default=Decimal("90"),
        gt=Decimal("0"),
        le=Decimal("100"),
        description=(
            "Hard UTC-month ceiling on Claude API spend, kept under the key's "
            "$100 Console limit to absorb estimation error and billing-period skew."
        ),
    )
    anthropic_daily_budget_usd: Decimal = Field(
        default=Decimal("5"),
        gt=Decimal("0"),
        description="Hard UTC-day ceiling on Claude API spend.",
    )
    anthropic_run_budget_usd: Decimal = Field(
        default=Decimal("1.50"),
        gt=Decimal("0"),
        description="Hard per-run ceiling on Claude API spend.",
    )
    anthropic_spend_ledger_path: Path = Field(
        default=Path("runs/api_spend.sqlite"),
        description="Private SQLite ledger of Claude API reservations and settlements.",
    )
    anthropic_reservation_stale_seconds: int = Field(
        default=900,
        ge=60,
        description=(
            "Age after which an unsettled reservation is reported as spent. It "
            "keeps counting at its full amount either way."
        ),
    )

    scraper_api_key: SecretStr | None = Field(
        default=None,
        description="API key for the selected scraping provider.",
    )
    scraper_provider: Literal["generic", "apify"] = Field(
        default="generic",
        description="Scraping provider adapter used by ScraperService.",
    )
    scraper_base_url: HttpUrl = Field(
        default="https://api.sociavault.com",
        description="Base URL for the scraping provider API.",
    )
    scraper_recent_videos_path: str = Field(
        default="/videos/recent",
        description="Endpoint path for recent account video discovery.",
    )
    youtube_discovery_provider: Literal["yt_dlp", "configured"] = Field(
        default="yt_dlp",
        description=(
            "Use free local yt-dlp channel discovery for YouTube Shorts, or route "
            "YouTube through the configured scraping provider."
        ),
    )
    youtube_apify_fallback_enabled: bool = Field(
        default=False,
        description=(
            "Allow one charge-capped Apify fallback when local YouTube discovery "
            "returns no usable metadata."
        ),
    )
    youtube_local_max_items: int = Field(
        default=12,
        ge=1,
        le=50,
        description=(
            "Maximum recent Shorts inspected per YouTube profile with yt-dlp; "
            "keep this above the local media-analysis candidate pool."
        ),
    )
    youtube_local_discovery_timeout_seconds: float = Field(
        default=120.0,
        ge=10.0,
        le=600.0,
        description="Maximum wall-clock time for one local YouTube metadata request.",
    )
    youtube_local_discovery_concurrency: int = Field(
        default=2,
        ge=1,
        le=4,
        description="Maximum concurrent free yt-dlp profile metadata requests.",
    )
    tiktok_discovery_provider: Literal["yt_dlp", "configured"] = Field(
        default="configured",
        description=(
            "Use free local yt-dlp profile discovery for TikTok, or route TikTok "
            "through the configured scraping provider."
        ),
    )
    tiktok_local_max_items: int = Field(
        default=25,
        ge=1,
        le=100,
        description="Maximum recent posts inspected per TikTok profile with yt-dlp.",
    )
    tiktok_local_discovery_timeout_seconds: float = Field(
        default=90.0,
        ge=10.0,
        le=300.0,
        description="Maximum wall-clock time for one local TikTok metadata request.",
    )
    tiktok_download_impersonation_enabled: bool = Field(
        default=False,
        description=(
            "Ask yt-dlp to impersonate Chrome's TLS fingerprint for TikTok URLs. "
            "Requires the optional curl_cffi package; when it is missing the cycle "
            "fails instead of silently fetching without impersonation."
        ),
    )
    tiktok_account_sec_uids: Annotated[dict[str, str], NoDecode] = Field(
        default_factory=dict,
        description=(
            "Comma-separated handle=secUid pairs. A mapped account is listed "
            "through tiktokuser:<secUid>, which skips the profile page TikTok "
            "strips for datacenter IPs; unmapped accounts use the profile URL."
        ),
    )
    tiktok_local_discovery_concurrency: int = Field(
        default=2,
        ge=1,
        le=4,
        description="Maximum concurrent free TikTok profile metadata requests.",
    )
    tiktok_local_profile_attempts: int = Field(
        default=2,
        ge=1,
        le=3,
        description=(
            "Bounded attempts for transient local TikTok provider failures. Empty "
            "and restricted profiles are never retried."
        ),
    )
    tiktok_local_cache_ttl_seconds: int = Field(
        default=10 * 60,
        ge=60,
        le=6 * 60 * 60,
        description=(
            "Freshness window for free local TikTok profile results. A short TTL "
            "lets the daily YouTube goal notice newly posted source videos."
        ),
    )
    youtube_search_fallback_enabled: bool = Field(
        default=False,
        description=(
            "Search YouTube locally with yt-dlp only after configured profile "
            "candidates fail every source-quality gate."
        ),
    )
    youtube_search_primary_enabled: bool = Field(
        default=False,
        description=(
            "Include bounded local YouTube search alongside named profiles so any "
            "quality-approved channel can compete for selection."
        ),
    )
    youtube_search_queries: Annotated[tuple[str, ...], NoDecode] = Field(
        default=(
            "GTA 6 gameplay police chase shorts",
            "GTA 6 funny moments gameplay shorts",
            "GTA 6 stunt crash gameplay shorts",
        ),
        description=(
            "Pipe-separated, operator-controlled YouTube fallback search queries."
        ),
    )
    youtube_search_max_results_per_query: int = Field(
        default=6,
        ge=1,
        le=10,
        description="Maximum metadata results inspected for one fallback query.",
    )
    youtube_search_append_current_year: bool = Field(
        default=True,
        description=(
            "Append the current UTC year when a fallback query has no explicit year."
        ),
    )
    youtube_search_tournament_context_enabled: bool = Field(
        default=True,
        description=(
            "Add one locally resolved marquee-tournament hint to fallback queries."
        ),
    )
    youtube_search_tournament_override: str | None = Field(
        default=None,
        description=(
            "Optional safe tournament label that replaces the local calendar hint."
        ),
    )
    youtube_search_tournament_override_year: int | None = Field(
        default=None,
        ge=2020,
        le=2100,
        description="Season year for the time-bounded tournament override.",
    )
    youtube_search_tournament_override_expires_at: datetime | None = Field(
        default=None,
        description="Aware UTC expiry after which the tournament override is ignored.",
    )
    youtube_search_tournament_grace_days: int = Field(
        default=7,
        ge=0,
        le=14,
        description=(
            "Days after a marquee event when its highlights remain search-relevant."
        ),
    )
    youtube_search_max_total_results: int = Field(
        default=12,
        ge=1,
        le=30,
        description="Maximum unique metadata results returned by fallback search.",
    )
    youtube_search_allowed_accounts: Annotated[frozenset[str], NoDecode] = Field(
        default_factory=frozenset,
        description=(
            "Optional comma-separated source-channel allowlist for YouTube fallback "
            "review. Live publishing independently requires approved rights grants."
        ),
    )
    youtube_clean_source_substitution_enabled: bool = Field(
        default=False,
        description=(
            "Search locally for a metadata-matched clean copy when local vision "
            "rejects a YouTube source for third-party creator branding."
        ),
    )
    youtube_clean_replacement_max_sources: int = Field(
        default=2,
        ge=1,
        le=3,
        description=(
            "Maximum creator-branded sources used to seed clean-copy searches per run."
        ),
    )
    youtube_clean_replacement_allowed_accounts: Annotated[
        frozenset[str], NoDecode
    ] = Field(
        # Empty on purpose: the only "official" GTA channel is Rockstar's, and
        # its footage is exactly what this channel may not repost. Clean-source
        # substitution therefore cannot be enabled (the validator refuses).
        default_factory=frozenset,
        description=(
            "Reviewed official YouTube channels eligible for clean-source discovery. "
            "Discovery never grants reuse rights; live publishing still requires an "
            "approved account and active rights-ledger grant."
        ),
    )
    youtube_same_moment_match_enabled: bool = Field(
        default=False,
        description=(
            "Require local frame-fingerprint verification before a reviewed "
            "official result can replace a creator-branded YouTube source."
        ),
    )
    youtube_official_alternative_enabled: bool = Field(
        default=False,
        description=(
            "When no same-camera copy verifies, allow local highlight mining from "
            "a metadata-matched reviewed official source. The result is treated as "
            "a distinct point and still passes media, approval, and reuse-rights gates."
        ),
    )
    youtube_same_moment_max_preview_candidates: int = Field(
        default=3,
        ge=1,
        le=4,
        description=(
            "Maximum official low-resolution previews compared for one branded "
            "source."
        ),
    )
    youtube_same_moment_max_scan_seconds: float = Field(
        default=900.0,
        ge=30.0,
        le=900.0,
        description="Maximum duration fingerprinted from one official preview.",
    )
    youtube_same_moment_min_aligned_frames: int = Field(
        default=12,
        ge=6,
        le=40,
        description="Minimum contiguous 2fps frames required for a visual match.",
    )
    youtube_same_moment_min_source_coverage: float = Field(
        default=0.35,
        ge=0.2,
        le=1.0,
        description="Minimum fraction of the branded source window that must align.",
    )
    youtube_same_moment_min_similarity: float = Field(
        default=0.80,
        ge=0.6,
        le=0.99,
        description="Fail-closed visual similarity threshold for clean substitution.",
    )
    apify_api_base_url: HttpUrl = Field(
        default="https://api.apify.com/v2",
        description="Base URL for the Apify API.",
    )
    apify_tiktok_actor_id: str = Field(
        default="clockworks/tiktok-scraper",
        description="Apify Actor ID used for TikTok discovery.",
    )
    apify_youtube_shorts_actor_id: str = Field(
        default="streamers/youtube-shorts-scraper",
        description="Apify Actor ID used for YouTube Shorts discovery.",
    )
    apify_max_items: int = Field(
        default=5,
        ge=1,
        le=50,
        description="Maximum videos requested from Apify per account canary run.",
    )
    apify_run_timeout_seconds: int = Field(
        default=120,
        ge=30,
        le=600,
        description="Maximum seconds Apify should wait for synchronous Actor results.",
    )
    apify_max_total_charge_usd: float = Field(
        default=0.50,
        gt=0,
        le=5,
        description="Hard Apify charge ceiling applied independently to every Actor run.",
    )
    apify_oldest_post_age_days: int = Field(
        default=30,
        ge=1,
        le=3650,
        description="Discovery freshness window supplied to actors that support it.",
    )
    scraper_max_concurrency: int = Field(
        default=1,
        ge=1,
        le=5,
        description="Maximum concurrent paid scraper runs across target accounts.",
    )
    scraper_cache_enabled: bool = Field(
        default=True,
        description="Reuse recent normalized discovery results to avoid duplicate paid runs.",
    )
    scraper_cache_ttl_seconds: int = Field(
        default=6 * 60 * 60,
        ge=0,
        description="Lifetime of a local discovery result before Apify is called again.",
    )
    scraper_cache_dir: Path = Field(
        default=Path("runs/.cache/scraper"),
        description="Private local cache for normalized scraper results.",
    )
    competitor_intelligence_enabled: bool = Field(
        default=False,
        description=(
            "Capture public metadata from competing channels into a private "
            "ledger. Off by default because it is the one path that fetches "
            "pages the pipeline has no rights relationship with."
        ),
    )
    competitor_intelligence_channels: Annotated[tuple[str, ...], NoDecode] = Field(
        default=(),
        description=(
            "YouTube handles of competing channels, pipe-separated. Unset means "
            "the capture has nothing to read and says so."
        ),
    )
    competitor_quality_reference_channels: Annotated[tuple[str, ...], NoDecode] = Field(
        default=("example_creator_b", "example_creator_c"),
        description=(
            "Handles whose recent uploads define the production bar competing "
            "channels are held to. The bar is measured from these rather than "
            "hardcoded, so it moves when the reference does."
        ),
    )
    competitor_intelligence_ledger_path: Path = Field(
        default=Path("runs/competitor_intelligence.sqlite"),
        description="Private SQLite store for captured competitor metadata.",
    )
    competitor_intelligence_max_videos_per_channel: int = Field(
        default=30,
        ge=1,
        le=200,
        description=(
            "Videos read per channel per pass. Full metadata extraction is one "
            "page fetch per video, so this is the main cost and rate-limit knob."
        ),
    )
    competitor_intelligence_timeout_seconds: float = Field(
        default=600.0,
        ge=30.0,
        le=3_600.0,
        description="Maximum time one channel's metadata capture may run.",
    )
    trend_intelligence_enabled: bool = Field(
        default=True,
        description=(
            "Build a bounded niche metadata profile for the platform optimizer."
        ),
    )
    trend_intelligence_external_search_enabled: bool = Field(
        default=False,
        description=(
            "Allow one cached, bounded local YouTube search to supplement the seed pool."
        ),
    )
    trend_intelligence_max_samples: int = Field(
        default=24,
        ge=1,
        le=100,
        description="Maximum public metadata records retained for trend analysis.",
    )
    trend_intelligence_max_examples: int = Field(
        default=5,
        ge=1,
        le=5,
        description="Maximum title and caption examples passed to the optimizer.",
    )
    niche_trend_guidance_enabled: bool = Field(
        default=True,
        description=(
            "Pass the weekly digest's rising and fading niche patterns to the "
            "optimizer as advisory context. Reads the competitor ledger the "
            "digest already keeps, so it adds no fetch. Advisory only: the "
            "platform title rules and the naming limits still bind, and an "
            "empty or disabled ledger simply contributes nothing."
        ),
    )
    niche_trend_guidance_max_items: int = Field(
        default=3,
        ge=1,
        le=5,
        description=(
            "Rising and fading patterns shown to the optimizer, per direction. "
            "The digest ranks by how far each pattern moved, so a short list "
            "is the strongest movement rather than an arbitrary slice."
        ),
    )
    trend_intelligence_queries: Annotated[tuple[str, ...], NoDecode] = Field(
        default=(
            "GTA 6 gameplay",
            "GTA 6 funny moments",
            "GTA 6 police chase",
        ),
        description=(
            "Bounded public YouTube search queries used only when external trend search is enabled."
        ),
    )
    min_source_view_count: int = Field(
        default=50_000,
        ge=0,
        description=(
            "Minimum view count required before local quality analysis; the vision "
            "gate remains authoritative for final selection."
        ),
    )
    tiktok_to_youtube_min_source_view_count: int | None = Field(
        default=None,
        ge=0,
        description=(
            "TikTok-source view floor for TikTok-to-YouTube. Unset uses "
            "MIN_SOURCE_VIEW_COUNT."
        ),
    )
    youtube_to_tiktok_min_source_view_count: int | None = Field(
        default=None,
        ge=0,
        description=(
            "YouTube-source view floor for YouTube-to-TikTok. Unset uses "
            "MIN_SOURCE_VIEW_COUNT."
        ),
    )
    preferred_source_view_count: int = Field(
        default=500_000,
        ge=0,
        description="View-count target that receives ranking priority during source selection.",
    )
    preferred_source_accounts: Annotated[frozenset[str], NoDecode] = Field(
        default_factory=frozenset,
        description=(
            "Source accounts whose candidates win a tie during scout ranking. "
            "The weekly digest measures day-1 retention by origin account, and "
            "this is the one knob that applies that finding: the account list "
            "itself is pooled before ranking, so its order decides nothing. "
            "Ranked below every per-video quality signal so it breaks a tie "
            "rather than promoting a worse clip."
        ),
    )
    source_require_gta6_mention: bool = Field(
        default=True,
        description=(
            "Reject a source whose caption and hashtags do not name GTA 6 "
            "(gta6, gta 6, gta vi, grand theft auto 6, or Leonida). Captions "
            "naming GTA 5, GTA Online, GTA RP or a GTA 5 place are rejected "
            "regardless of this switch."
        ),
    )
    min_source_action_score: int = Field(
        default=3,
        ge=0,
        description="Minimum tennis-action keyword score required for source selection.",
    )
    reject_preedited_source_formats: bool = Field(
        default=True,
        description=(
            "Reject ranking, countdown, and compilation edits at the metadata "
            "filter and the local-vision gate. Obstructive text, persistent "
            "creator text, and foreign watermarks are gated separately."
        ),
    )
    min_source_weighted_engagement_rate: float = Field(
        default=0.01,
        ge=0,
        le=1,
        description="Minimum weighted interaction rate when engagement metrics are present.",
    )
    min_source_duration_seconds: float = Field(
        default=30.0,
        ge=0,
        description=(
            "Minimum known source duration accepted for a candidate video. Set "
            "below the target window length to admit single-point clips that are "
            "already the right length rather than discarding them unseen."
        ),
    )
    source_short_edit_rescue_enabled: bool = Field(
        default=False,
        description=(
            "Allow an otherwise qualified source shorter than the preferred "
            "30-second floor to produce a 20-30 second edit. Normal 30-45 second "
            "sources remain preferred, and every rescued edit keeps the same "
            "rights, media, vision, render, and human-approval gates."
        ),
    )
    source_short_edit_rescue_min_seconds: float = Field(
        default=MIN_TARGET_RENDER_SECONDS,
        ge=MIN_TARGET_RENDER_SECONDS,
        lt=PREFERRED_TARGET_RENDER_SECONDS,
        description=(
            "Shortest complete source accepted by the opt-in short-edit rescue. "
            "This cannot undercut the renderer's 20-second safety floor."
        ),
    )
    max_source_duration_seconds: float = Field(
        default=90.0,
        gt=0,
        description="Maximum known source duration accepted for a candidate video.",
    )
    source_segment_mining_enabled: bool = Field(
        default=False,
        description=(
            "Allow local analysis to mine one continuous short-form window from a "
            "longer source video."
        ),
    )
    source_segment_max_duration_seconds: float = Field(
        default=720.0,
        gt=0,
        le=1_800,
        description="Maximum source duration accepted by the local highlight miner.",
    )
    source_segment_target_duration_seconds: float = Field(
        default=36.0,
        ge=15.0,
        le=45.0,
        description=(
            "Length of the continuous action window selected from a long source. "
            "Completion rate drives short-form distribution, so a shorter window "
            "that is watched to the end generally travels further than a longer "
            "one that is abandoned; the floor is 15s to keep a full point intact."
        ),
    )
    source_segment_scan_stride_seconds: float = Field(
        default=3.0,
        gt=0,
        le=45.0,
        description="Spacing between deterministic highlight-window candidates.",
    )
    source_segment_candidate_limit: int = Field(
        default=2,
        ge=1,
        le=5,
        description="Maximum long sources downloaded and mined per discovery pool.",
    )
    source_segment_visual_candidate_count: int = Field(
        default=1,
        ge=1,
        le=3,
        description=(
            "Maximum non-overlapping windows compared in one local vision request."
        ),
    )
    max_source_age_days: int = Field(
        default=90,
        ge=1,
        le=3650,
        description="Maximum known source age accepted for current-trend discovery.",
    )
    source_min_age_days: float = Field(
        default=0.0,
        ge=0,
        le=3650,
        description=(
            "Minimum known source age required before a named-profile candidate "
            "becomes eligible. Reposting a creator's clip the moment it appears "
            "reads as instant copying; holding it for a few days keeps the "
            "destination channel on a deliberate schedule. 0 disables the hold "
            "and preserves the historical one-day future-dating tolerance."
        ),
    )
    primary_source_ignores_max_age: bool = Field(
        default=False,
        description=(
            "Exempt sources published by a PRIMARY target account from "
            "MAX_SOURCE_AGE_DAYS so the licensed back catalogue stays usable. "
            "Backup-tier and search-discovered sources keep the ceiling."
        ),
    )
    source_download_timeout_seconds: float = Field(
        default=180.0,
        gt=0,
        description="Maximum wall-clock seconds for downloading one source video.",
    )
    source_cache_enabled: bool = Field(
        default=True,
        description="Cache acquired source media so probing and rendering share one download.",
    )
    source_cache_dir: Path = Field(
        default=Path("runs/.cache/sources"),
        description="Private local cache for acquired source MP4 files.",
    )
    source_cache_ttl_seconds: int = Field(
        default=24 * 60 * 60,
        ge=0,
        description="Lifetime of a locally cached source media file.",
    )
    source_preview_enabled: bool = Field(
        default=False,
        description=(
            "Mine known long-form sources from a private low-resolution preview "
            "before acquiring the full-quality file."
        ),
    )
    source_preview_cache_dir: Path = Field(
        default=Path("runs/.cache/source-previews"),
        description="Private temporary cache for bounded source-analysis previews.",
    )
    source_preview_cache_ttl_seconds: int = Field(
        default=6 * 60 * 60,
        ge=0,
        description="Maximum lifetime of an abandoned source preview.",
    )
    source_preview_max_height: int = Field(
        default=360,
        ge=240,
        le=720,
        description="Maximum video height requested for source-analysis previews.",
    )
    source_preview_max_bytes: int = Field(
        default=100 * 1024 * 1024,
        ge=1024 * 1024,
        description="Hard byte ceiling for one temporary source preview.",
    )
    source_url_dns_validation_enabled: bool = Field(
        default=True,
        description="Resolve source hosts and reject private-network destinations.",
    )
    provider_upload_dns_validation_enabled: bool = Field(
        default=True,
        description="Resolve provider-supplied upload hosts and reject private destinations.",
    )
    youtube_source_host_suffixes: Annotated[frozenset[str], NoDecode] = Field(
        default_factory=lambda: frozenset(
            {"youtube.com", "youtu.be", "googlevideo.com"}
        ),
        description="Trusted hostname suffixes accepted for YouTube source acquisition.",
    )
    tiktok_source_host_suffixes: Annotated[frozenset[str], NoDecode] = Field(
        default_factory=lambda: frozenset(
            {
                "tiktok.com",
                "tiktokcdn.com",
                "tiktokcdn-us.com",
                "byteoversea.com",
                "ibytedtos.com",
                "musical.ly",
            }
        ),
        description="Trusted hostname suffixes accepted for TikTok source acquisition.",
    )
    source_analysis_enabled: bool = Field(
        default=True,
        description="Probe top source candidates locally before strategy and rendering.",
    )
    source_analysis_candidate_limit: int = Field(
        default=6,
        ge=1,
        le=10,
        description=(
            "Maximum metadata-ranked candidates downloaded for local analysis; "
            "processing stops after the accepted-candidate limit is reached."
        ),
    )
    source_analysis_accepted_limit: int = Field(
        default=2,
        ge=1,
        le=5,
        description="Stop local analysis after this many candidates pass every quality gate.",
    )
    source_vision_candidate_limit: int = Field(
        default=6,
        ge=1,
        le=10,
        description=(
            "Maximum uncached requests sent to local vision per discovery cycle; "
            "cheap deterministic and cached checks do not consume this ceiling."
        ),
    )
    source_analysis_cache_enabled: bool = Field(
        default=True,
        description="Reuse private source-analysis verdicts for unchanged media and settings.",
    )
    source_analysis_cache_dir: Path = Field(
        default=Path("runs/.cache/source-analysis"),
        description="Private JSON cache for deterministic and local-vision analysis results.",
    )
    source_analysis_cache_ttl_seconds: int = Field(
        default=7 * 24 * 60 * 60,
        ge=0,
        description="Lifetime of a source-analysis result before local recomputation.",
    )
    source_analysis_min_score: float = Field(
        default=55.0,
        ge=0,
        le=100,
        description="Minimum combined media quality score accepted for unattended editing.",
    )
    source_min_short_edge_pixels: int = Field(
        default=720,
        ge=240,
        description="Minimum probed resolution on the shorter source-video edge.",
    )
    source_min_long_edge_pixels: int = Field(
        default=1280,
        ge=320,
        description="Minimum probed resolution on the longer source-video edge.",
    )
    source_min_fps: float = Field(
        default=23.5,
        gt=0,
        description="Minimum probed frame rate accepted by the local media gate.",
    )
    source_min_video_bitrate_bps: int = Field(
        default=600_000,
        ge=0,
        description=(
            "Minimum probed source bitrate; below this the footage carries no "
            "detail a render can preserve. Set to 0 to disable. Sampled TikTok "
            "sources run 399k-1597k, so this floor drops only the worst tier; "
            "raise it deliberately and watch candidate supply, because the pool "
            "is small and the pixel gates already reject a large share."
        ),
    )
    source_max_upscale_factor: float = Field(
        default=1.0,
        ge=0,
        description=(
            "Largest enlargement the 1080x1920 contain fit may apply to a "
            "source; above it the render ships blown-up footage. Set to 0 to "
            "disable. At the default of 1.0 nothing is ever enlarged, which "
            "drops the 720x900 tier - in the sampled pool that is the whole of "
            "@example_creator_a, so raising it trades picture quality for supply."
        ),
    )
    source_upscale_rescue_enabled: bool = Field(
        default=False,
        description=(
            "Rescue sources narrower than the target width with Real-ESRGAN "
            "instead of rejecting them, so the vertical fit downscales rather "
            "than enlarges. Measured at ~1.4 fps (fp16, MPS), roughly 10-12 "
            "minutes of sustained GPU per 30s source, and it runs before the "
            "render on the same machine that already loses about one render in "
            "four to contention. Default off on purpose: turn it on for a few "
            "runs and watch the render-failure count before leaving it on."
        ),
    )
    source_upscale_target_width: int = Field(
        default=1080,
        ge=480,
        le=2160,
        description=(
            "Width a rescued source is lifted to. Matches the 1080-wide "
            "vertical canvas, so a rescued source is fitted, never enlarged."
        ),
    )
    source_upscale_model_path: Path = Field(
        default=Path("models/realesr-general-x4v3.pth"),
        description=(
            "Real-ESRGAN realesr-general-x4v3 checkpoint. Not vendored: fetch "
            "it from the Real-ESRGAN releases into models/ before enabling."
        ),
    )
    source_upscale_python_bin: str = Field(
        default="python",
        min_length=1,
        description=(
            "Interpreter for the isolated torch environment; the pipeline venv "
            "has no torch. Must be absolute or a bare name, so point this at an "
            "absolute .venv-vsr/bin/python before enabling the rescue - a "
            "relative path is rejected, and the default bare name resolves to "
            "an interpreter without torch."
        ),
    )
    source_upscale_timeout_seconds: float = Field(
        default=2_400.0,
        gt=0,
        description=(
            "Maximum wall-clock time for one source rescue. A 45s source at "
            "1.4 fps needs ~16 minutes, so this leaves headroom for contention."
        ),
    )
    source_upscale_fp16: bool = Field(
        default=True,
        description=(
            "Half precision on GPU; measured 1.23x faster with no visible "
            "quality difference. Ignored on CPU."
        ),
    )
    source_upscale_device: Literal["auto", "cuda", "mps", "cpu"] = Field(
        default="auto",
        description="Torch device for the rescue; auto prefers CUDA, then MPS.",
    )
    source_reject_ambiguous_aspect_ratios: bool = Field(
        default=False,
        description="Reject square and 3:4/4:5 crops instead of containing them on the 9:16 canvas.",
    )
    source_vertical_max_aspect_ratio: float = Field(
        default=0.65,
        gt=0,
        lt=1,
        description="Largest width/height ratio treated as a clean vertical source.",
    )
    source_landscape_min_aspect_ratio: float = Field(
        default=1.3,
        gt=1,
        description="Smallest width/height ratio treated as clean landscape footage.",
    )
    source_max_black_frame_ratio: float = Field(
        default=0.05,
        ge=0,
        le=1,
        description="Maximum fully black duration allowed in a source candidate.",
    )
    source_min_mean_motion: float = Field(
        default=1.5, ge=0, le=100,
        description="Reject static or slideshow footage whose mean sampled motion is below this floor.",
    )
    source_analysis_timeout_seconds: float = Field(
        default=120.0,
        gt=0,
        description="Maximum time for each local ffprobe or FFmpeg analysis pass.",
    )
    source_motion_sample_fps: float = Field(
        default=2.0,
        gt=0,
        le=10,
        description="Low-resolution sample rate used for inexpensive motion analysis.",
    )
    source_max_scene_change_count: int = Field(
        default=5,
        ge=0,
        le=20,
        description=(
            "Maximum major visual transitions allowed in a coherent short tennis "
            "story; calibrated to the observed ceiling in approved AEP references."
        ),
    )
    source_vision_salvage_max_scene_change_count: int = Field(
        default=32,
        ge=1,
        le=60,
        description=(
            "Hard transition ceiling for a high-edit candidate that may receive "
            "strict local-vision coherence review instead of immediate rejection."
        ),
    )
    source_vision_high_edit_min_action_score: int = Field(
        default=8,
        ge=0,
        le=10,
        description=(
            "Minimum local-vision action score for a premium high-edit tennis story "
            "that is not one continuous point."
        ),
    )
    source_vision_high_edit_min_viral_score: int = Field(
        default=9,
        ge=0,
        le=10,
        description=(
            "Minimum local-vision viral score for a premium high-edit tennis story "
            "that is not one continuous point."
        ),
    )
    ffmpeg_bin: str = Field(
        default="ffmpeg",
        description="FFmpeg executable used for local source analysis.",
    )
    ffprobe_bin: str = Field(
        default="ffprobe",
        description="FFprobe executable used for media validation.",
    )
    source_vision_enabled: bool = Field(
        default=False,
        description="Use a local Ollama vision model to verify visible tennis action.",
    )
    gta_clip_check_enabled: bool = Field(
        default=False,
        description=(
            "Before a source is accepted, show Claude frames from the chosen "
            "window and reject it when the footage is GTA 5 or another older "
            "GTA, not gameplay, or a clip where nothing happens. Needs the "
            "Anthropic key; an API failure skips the source for the cycle "
            "instead of passing it."
        ),
    )
    gta_clip_check_model: str = Field(
        default="claude-sonnet-5-5",
        description="Claude model for the GTA clip check.",
    )
    gta_clip_check_frame_count: int = Field(
        default=6,
        ge=4,
        le=12,
        description="Frames from the chosen window shown to the GTA clip check.",
    )
    source_vision_provider: Literal["ollama", "anthropic"] = Field(
        default="ollama",
        description="Backend for the source vision gate.",
    )
    source_vision_required: bool = Field(
        default=False,
        description="Reject candidates when local semantic vision assessment is unavailable.",
    )
    source_vision_model: str = Field(
        default="qwen2.5vl:3b",
        description="Local Ollama vision model used for sampled-frame assessment.",
    )
    source_vision_frame_count: int = Field(
        default=4,
        ge=4,
        le=16,
        description=(
            "Number of timestamp-spaced JPEG frames sent to local vision; "
            "four frames fit one compact contact sheet."
        ),
    )
    source_vision_frame_width: int = Field(
        default=480,
        ge=320,
        le=1280,
        description=(
            "Maximum width of each sampled frame sent to local vision; smaller "
            "contact sheets reduce Ollama latency without changing source media."
        ),
    )
    source_vision_timeout_seconds: float = Field(
        default=120.0,
        gt=0,
        description="Maximum time allowed for one local Ollama vision assessment.",
    )
    source_creator_text_ocr_engine: Literal["macos_vision", "tesseract"] = Field(
        default="macos_vision",
        description=(
            "Deterministic local OCR engine used by creator-caption and watermark "
            "checks. Production Macs use Vision; Tesseract remains an explicit fallback."
        ),
    )
    source_burned_in_caption_gate_enabled: bool = Field(
        default=True,
        description=(
            "Keep creator-text rejection active when local OCR finds sentence-like "
            "burned-in captions in sampled frames."
        ),
    )
    source_vision_context_tokens: int = Field(
        default=4096,
        ge=4096,
        le=32768,
        description="Ollama context window reserved for sampled frames and structured output.",
    )
    source_vision_min_action_score: int = Field(
        default=6,
        ge=0,
        le=10,
        description="Minimum visible tennis-action score accepted by the vision gate.",
    )
    source_vision_min_vertical_fit_score: int = Field(
        default=6,
        ge=0,
        le=10,
        description=(
            "Minimum safe vertical-framing score accepted by the vision gate; "
            "rejects sources that already look zoomed, tightly cropped, or distorted."
        ),
    )
    source_vision_min_viral_moment_score: int = Field(
        default=6,
        ge=0,
        le=10,
        description="Minimum complete-moment score accepted by the vision gate.",
    )
    source_vision_admit_edit_formats: bool = Field(
        default=False,
        description=(
            "Also accept edited tennis formats: tributes, post-match montages, "
            "interviews and caption edits, which need not show one live point "
            "with a visible payoff. They still need a visible tennis court, real "
            "footage rather than graphics or photos, a strong complete story, "
            "safe framing, and must pass every watermark and creator-text gate."
        ),
    )
    ytdlp_format: str = Field(
        default=(
            "bv*[vcodec^=avc1][ext=mp4][height<=1920]+ba[ext=m4a]/"
            "b[ext=mp4][height<=1920]/bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b"
        ),
        description=(
            "yt-dlp source selector preferring bounded H.264 MP4 for reliable, "
            "fast local analysis and rendering."
        ),
    )

    render_provider: RenderProvider = Field(
        default=RenderProvider.REMOTION,
        description="Default rendering provider used by the renderer service.",
    )
    render_output_dir: Path = Field(
        default=Path("runs"),
        description="Root directory the Remotion renderer writes MP4s into; also the "
        "containment root validated before local approval and publishing.",
    )
    render_output_retention_days: int = Field(
        default=3,
        ge=1,
        le=365,
        description="Age after which rendered run directories under the render output "
        "root may be pruned; the audit trail keeps its own longer retention.",
    )
    remotion_project_dir: Path = Field(
        default=Path("watermark"),
        description="Directory of the Remotion project used for self-hosted rendering.",
    )
    remotion_composition_id: str = Field(
        default="AlcarazEdit",
        description="Remotion composition id rendered for the final edit.",
    )
    render_max_attempts: int = Field(
        default=2,
        ge=1,
        le=5,
        description=(
            "How many times one candidate's render may be attempted before it is "
            "discarded. Failures are overwhelmingly timeouts under machine "
            "contention, and a candidate reaching the renderer has already spent "
            "discovery, the quality gates, rights, vision and the strategist, so "
            "one retry is far cheaper than the run it saves. Set to 1 to restore "
            "the previous discard-on-first-failure behaviour."
        ),
    )
    render_max_source_failovers: int = Field(
        default=1,
        ge=0,
        le=5,
        description=(
            "Maximum alternate scouted sources selected after a source-specific "
            "failure, such as an unavailable download or an unrepairable watermark."
        ),
    )
    render_telemetry_enabled: bool = Field(
        default=True,
        description=(
            "Record bounded per-attempt render timing and source-risk evidence so "
            "candidate selection and operations targets use production outcomes."
        ),
    )
    render_telemetry_path: Path = Field(
        default=Path("runs/render_telemetry.sqlite"),
        description="Private SQLite store for render outcomes and source reliability.",
    )
    render_telemetry_history_days: int = Field(
        default=30,
        ge=1,
        le=365,
        description="Rolling history used to rank source-account render reliability.",
    )
    render_telemetry_min_account_attempts: int = Field(
        default=3,
        ge=1,
        le=100,
        description=(
            "Settled attempts required before source-account reliability affects ranking."
        ),
    )
    render_success_target: float = Field(
        default=0.85,
        ge=0.5,
        le=1.0,
        description="Operating target for successful render attempts.",
    )
    render_slo_minimum_attempts: int = Field(
        default=20,
        ge=5,
        le=1000,
        description=(
            "Terminal render outcomes required before the rolling render SLO can "
            "pass, fail, or alert. Smaller samples remain explicitly collecting."
        ),
    )
    render_p95_target_seconds: float = Field(
        default=720.0,
        ge=60.0,
        le=3600.0,
        description="Operating target for the rolling p95 successful render duration.",
    )
    remotion_render_timeout_seconds: float = Field(
        default=1200.0,
        gt=0,
        description=(
            "Maximum wall-clock seconds for a single Remotion render invocation. "
            "Doubled for the move to 60 fps and deliberately left here when that "
            "was reverted: at 30 fps the median successful render was 3.3 minutes, "
            "so this is roughly six times the median rather than three. The extra "
            "headroom costs nothing on a render that would have finished and "
            "converts the slow tail into successes instead of discarded "
            "candidates. Lower it only to detect a genuine hang sooner, and weigh "
            "that against render_max_attempts spending the budget twice."
        ),
    )
    remotion_node_bin: str = Field(
        default="node",
        description="Node.js executable used to run the Remotion render script.",
    )
    remotion_bundle_cache_dir: Path = Field(
        default=Path("watermark/.cache/remotion-bundle"),
        description="Persistent Remotion bundle directory reused between local renders.",
    )
    remotion_render_lock_path: Path = Field(
        default=Path("watermark/.cache/render.lock"),
        description="Cross-process lock that prevents concurrent bundle-cache corruption.",
    )
    remotion_render_concurrency: int = Field(
        default=2,
        ge=1,
        le=8,
        description="Maximum Chromium render concurrency passed to Remotion.",
    )
    remotion_video_bitrate_cap_bps: int = Field(
        default=10_000_000,
        ge=1_000_000,
        le=50_000_000,
        description=(
            "Maximum H.264 video bitrate selected for the first Remotion encode. "
            "The renderer also derives a lower duration-aware Telegram limit, so "
            "the reviewed file normally needs no second lossy delivery transcode."
        ),
    )
    render_burn_hook_text: bool = Field(
        default=False,
        description="Burn strategist hook text into the video; disabled to keep match footage clean.",
    )
    source_watermark_cleanup_accounts: Annotated[
        frozenset[str], NoDecode
    ] = Field(
        default_factory=frozenset,
        description=(
            "Explicit source accounts whose known creator mark may be cleaned. "
            "Only list accounts whose agreement separately permits watermark "
            "removal; a stored template and canary controls are also required."
        ),
    )
    source_watermark_quality_profile: Literal["balanced", "strict"] = Field(
        default="balanced",
        description=(
            "Watermark cleanup quality policy. 'strict' refuses opaque covers, "
            "cleanup crops, invented clean-plate pixels, moving-subject contact, "
            "weak donor evidence, non-clean-plate repair backends, and automatic "
            "approval. It trades source yield for a cleaner, human-reviewed result."
        ),
    )
    source_watermark_selected_window_first: bool = Field(
        default=True,
        description=(
            "Scan the exact source window used by the edit before scanning unused "
            "footage. A clean selected window ends the scan; a detected mark "
            "escalates to the affordable wider window so shifting and trimming "
            "remain based only on footage that was actually checked."
        ),
    )
    source_watermark_max_scan_seconds: float = Field(
        default=300.0,
        ge=0.0,
        le=3600.0,
        description=(
            "Largest source window eligible for a wider creator-watermark scan. "
            "Selected-window-first mode checks only footage used by the edit when "
            "it is clean, then expands up to this bound after a mark is found so "
            "shift and trim decisions have complete evidence. Longer sources use "
            "the approved window plus the detector's lead/tail margin."
        ),
    )
    source_watermark_detection_budget_seconds: float = Field(
        default=30.0,
        gt=0.0,
        le=600.0,
        description=(
            "Wall-clock the creator-watermark scan may spend on one candidate. A "
            "duration cap alone is a poor budget: the mask pass costs time in "
            "proportion to the footage it decodes, so the same 300-second cap is "
            "cheap for a short clip and two minutes of the posting window for a "
            "long one. This converts to a number of seconds of footage at the "
            "measured scan rate, and whichever bound is tighter decides the "
            "window. Raising it buys deeper escalation after a selected-window hit; "
            "lowering it buys more candidates evaluated per posting window."
        ),
    )
    source_watermark_template_dir: Path = Field(
        default=Path("runs/watermark-templates"),
        description=(
            "Operator-supplied directory holding one captured watermark template per "
            "source account, named '<handle>.wmtemplate.pgm' and produced by "
            "manage_watermark_templates.py. The captured marks belong to the source "
            "creators, so this directory is never committed; it is gitignored the same "
            "way operator-supplied ProPainter mask directories are. When an account has "
            "no template installed, source-watermark detection returns nothing and no "
            "footage is edited."
        ),
    )
    source_watermark_scan_cache_enabled: bool = Field(
        default=True,
        description="Reuse completed watermark scans for identical source bytes and policy.",
    )
    source_watermark_scan_cache_dir: Path = Field(
        default=Path("runs/.cache/watermark-scans"),
        description="Owner-only content-addressed source-watermark scan cache.",
    )
    source_watermark_scan_cache_ttl_seconds: int = Field(
        default=7 * 24 * 60 * 60,
        ge=60,
        le=90 * 24 * 60 * 60,
        description="Freshness window for successful source-watermark scans.",
    )
    source_watermark_canary_enabled: bool = Field(
        default=False,
        description=(
            "Require marked and clean controls for every templated cleanup account, "
            "plus a full repair/render fixture, before a LaunchAgent deploy."
        ),
    )
    source_watermark_canary_dir: Path = Field(
        default=Path("runs/watermark-canary"),
        description=(
            "Owner-only directory containing the private watermark canary fixture, "
            "manifest, and latest secret-free result."
        ),
    )
    video_inpainting_backend: Literal[
        "disabled",
        "propainter_local",
        "propainter_remote",
        "vsr_local",
        "clean_plate_local",
    ] = Field(
        default="disabled",
        description=(
            "Optional local or remote video-inpainting backend. It remains disabled unless "
            "the operator explicitly enables it for rights-cleared source accounts."
        ),
    )
    propainter_repo_dir: Path = Field(
        default=Path("third_party/ProPainter"),
        description="Path to a trusted checkout of the official S-Lab ProPainter repository.",
    )
    propainter_python_bin: str = Field(
        default="python",
        min_length=1,
        description="Python interpreter belonging to the isolated ProPainter environment.",
    )
    propainter_timeout_seconds: float = Field(
        default=1_800.0,
        ge=30.0,
        le=14_400.0,
        description="Maximum wall-clock time for one bounded ProPainter inference pass.",
    )
    propainter_gpu_probe_timeout_seconds: float = Field(
        default=20.0,
        ge=1.0,
        le=120.0,
        description="Maximum time allowed for the isolated PyTorch CUDA capability probe.",
    )
    propainter_subvideo_length: int = Field(
        default=80,
        ge=20,
        le=160,
        description="Maximum ProPainter sub-video frame count before VRAM-aware reduction.",
    )
    propainter_neighbor_length: int = Field(
        default=10,
        ge=2,
        le=20,
        description="Even-sized local temporal neighborhood passed to ProPainter.",
    )
    propainter_ref_stride: int = Field(
        default=10,
        ge=1,
        le=40,
        description="Global reference-frame stride passed to ProPainter.",
    )
    propainter_context_seconds: float = Field(
        default=1.0,
        ge=0.25,
        le=3.0,
        description="Clean temporal context retained before and after each masked interval.",
    )
    propainter_crop_margin_pixels: int = Field(
        default=48,
        ge=8,
        le=256,
        description="Spatial context added around each detected object-removal mask.",
    )
    propainter_fp16: bool = Field(
        default=True,
        description="Use half precision on CUDA to reduce inference time and VRAM pressure.",
    )
    propainter_noncommercial_use_confirmed: bool = Field(
        default=False,
        description=(
            "Operator acknowledgement that the S-Lab model is being used only under "
            "its non-commercial license when no commercial permission is recorded."
        ),
    )
    propainter_commercial_license_reference: str | None = Field(
        default=None,
        max_length=1_000,
        description=(
            "Non-secret reference to separate ProPainter commercial permission, when held."
        ),
    )
    vsr_repo_dir: Path = Field(
        default=Path("third_party/VideoSubtitleRemover"),
        description=(
            "Path to a trusted checkout of the reviewed MIT VideoSubtitleRemover adapter."
        ),
    )
    clean_plate_python_bin: str = Field(
        default="python",
        min_length=1,
        description=(
            "Absolute path to the interpreter that owns cv2 and numpy, used to run "
            "tools/clean_plate.py. This package has neither on purpose, so the repair "
            "runs out of process; a bare name is refused because it would resolve to "
            "the pipeline's own interpreter and fail on import."
        ),
    )
    clean_plate_max_subject_pixels: int = Field(
        default=0,
        ge=0,
        description=(
            "Pixels per frame the repair may change on a moving subject before it is "
            "refused. Zero refuses any contact at all, which is the safe reading and "
            "the default. Raising it is a judgement call that cannot be made from the "
            "number alone: a player being erased and a mark that genuinely overlapped "
            "a moving graphic look the same at this magnitude. Measured on "
            "@example_creator_d/FakeYtId003, whose mark sits on a sliding scoreboard for about a "
            "second, a sound repair peaks at 1,665px across 20 frames; the erasure "
            "this gate was built to catch peaked at 1,560px across 5. Refusing costs "
            "the repair and falls back to cropping or to the reviewer."
        ),
    )
    auto_approve_avoided_source_marks: bool = Field(
        default=False,
        description=(
            "Publish without human approval when a detected source watermark was "
            "avoided rather than repaired - the edit shifted, trimmed or cropped away "
            "from it. Those outcomes invent no pixel: the frames that ship never "
            "carried the mark, so there is nothing for a reviewer to judge that the "
            "detector has not already decided. Deliberately does NOT cover 'repaired', "
            "where pixels are synthesised and every measured failure has lived, nor "
            "renders where no mark was found at all - that would remove review from "
            "the whole pipeline rather than from watermark handling. Off by default; "
            "turning it on is a decision to publish unattended."
        ),
    )
    source_mark_trim_min_seconds: float = Field(
        default=(
            PREFERRED_TARGET_RENDER_SECONDS - RENDER_DURATION_TOLERANCE_SECONDS
        ),
        ge=0.0,
        description=(
            "Shortest edit worth trimming to when a source mark cannot be shifted "
            "off. Below this the trim is refused and the ladder falls through to "
            "repairing instead. Zero disables trimming entirely.\n\n"
            "The default remains the preferred 30-second floor. The renderer accepts "
            "20-45s so the separate short-source rescue can use complete native "
            "clips, but watermark avoidance does not shorten an otherwise normal "
            "edit merely because that rescue exists."
        ),
    )
    clean_plate_max_guessed_share: float = Field(
        default=0.05,
        ge=0.0,
        le=1.0,
        description=(
            "Largest share of any one repaired frame that may be invented rather than "
            "recovered from another frame of the same shot. This backend rebuilds "
            "background from real pixels and reports what it could not reach; where no "
            "donor ever saw a pixel it falls back to diffusion, which is the blur the "
            "whole approach exists to avoid. It replaces the darkness bar, which is "
            "meaningless here: that bar counts pixels the repair turned dark against a "
            "source that still contains the mark, so removing bright lettering scores "
            "high for succeeding. Measured: a sound repair reports 0.00%; the same "
            "repair with its donor pool pushed too far away reported 16.2%."
        ),
    )
    clean_plate_timeout_seconds: float = Field(
        default=900.0,
        gt=0,
        description=(
            "Ceiling for one clean-plate repair or verification pass. A bounded, "
            "four-worker production replay repaired 301 frames in about 210s on the "
            "M1/16GB host. Kept under the 1800s scheduler cap so an overrun is reported "
            "as a repair failure instead of taking the whole run down with it."
        ),
    )
    clean_plate_workers: int = Field(
        default=4,
        ge=1,
        le=8,
        description=(
            "Target frames reconstructed concurrently by the clean-plate tool. "
            "OpenCV's nested worker pool is disabled during this bounded parallel loop."
        ),
    )
    clean_plate_intermediate_crf: int = Field(
        default=10,
        ge=0,
        le=30,
        description=(
            "H.264 CRF for the repaired source handed to Remotion. Ten is a "
            "near-lossless intermediate; the final delivery bitrate is controlled "
            "by Remotion so the repaired pixels do not accumulate avoidable loss."
        ),
    )
    clean_plate_scene_cut_threshold: float = Field(
        default=30.0,
        gt=0.0,
        le=100.0,
        description=(
            "Downscaled luma/histogram discontinuity that closes a clean-plate "
            "donor shot. Donors across a replay or camera cut are never used."
        ),
    )
    clean_plate_max_seam_excess: float = Field(
        default=24.0,
        ge=0.0,
        le=255.0,
        description=(
            "Maximum added luma discontinuity across a repaired region boundary."
        ),
    )
    clean_plate_max_flicker_excess: float = Field(
        default=18.0,
        ge=0.0,
        le=255.0,
        description=(
            "Maximum repaired-region temporal change beyond the source and its "
            "surrounding motion before boiling/flicker is refused."
        ),
    )
    source_watermark_qa_preview_enabled: bool = Field(
        default=True,
        description=(
            "Generate owner-only before/after/difference contact sheets for repaired "
            "regions and send them with the Telegram approval review."
        ),
    )
    source_watermark_quarantine_path: Path = Field(
        default=Path("runs/watermark-quarantine.sqlite"),
        description=(
            "Private per-account, per-repair-policy cleanup outcome ledger."
        ),
    )
    source_watermark_quarantine_failure_threshold: int = Field(
        default=3,
        ge=1,
        le=20,
        description=(
            "Consecutive mechanical watermark-removal failures before automatic "
            "cleanup is quarantined for that account and policy fingerprint."
        ),
    )
    source_watermark_quarantine_reviewer_threshold: int = Field(
        default=2,
        ge=1,
        le=20,
        description=(
            "Reviewer 'watermark visible' reports before cleanup is quarantined."
        ),
    )
    source_watermark_quarantine_seconds: int = Field(
        default=7 * 24 * 60 * 60,
        ge=60,
        le=90 * 24 * 60 * 60,
        description=(
            "Quarantine duration. A changed repair-policy fingerprint starts a new "
            "record, so a verified detector or repair revision can be canaried."
        ),
    )
    vsr_python_bin: str = Field(
        default="python",
        min_length=1,
        description="Python interpreter belonging to the isolated VSR environment.",
    )
    vsr_timeout_seconds: float = Field(
        default=1_800.0,
        ge=30.0,
        le=14_400.0,
        description="Maximum wall-clock time for one bounded VSR cleanup pass.",
    )
    vsr_gpu_index: int = Field(
        default=-1,
        ge=-1,
        le=16,
        description="VSR GPU index; -1 forces CPU mode and avoids CUDA requirements.",
    )
    vsr_mode: Literal["sttn", "lama", "propainter"] = Field(
        default="sttn",
        description=(
            "VSR inpainting mode. STTN uses temporal background exposure and is the "
            "default for live-action tennis."
        ),
    )
    vsr_noncommercial_use_confirmed: bool = Field(
        default=False,
        description=(
            "Operator acknowledgement that the VSR backend and its checkpoints are "
            "being used only non-commercially when no license record is configured."
        ),
    )
    vsr_license_reference: str | None = Field(
        default=None,
        max_length=1_000,
        description=(
            "Non-secret record of the reviewed VSR, backend, and model licenses."
        ),
    )
    vsr_tbe_flow_warp: bool = Field(
        default=True,
        description="Align neighboring frames before temporal background exposure.",
    )
    vsr_tbe_min_coverage: int = Field(
        default=3,
        ge=1,
        le=32,
        description="Minimum unmasked-frame coverage required for temporal filling.",
    )
    vsr_mask_dilate_pixels: int = Field(
        default=8,
        ge=0,
        le=64,
        description="Pixels added around the VSR mask to cover anti-aliased edges.",
    )
    vsr_mask_feather_pixels: int = Field(
        default=4,
        ge=0,
        le=32,
        description="Soft edge width used when compositing the VSR repair.",
    )
    vsr_edge_ring_pixels: int = Field(
        default=2,
        ge=0,
        le=16,
        description="Color-match ring width used around the repaired region.",
    )
    source_mark_refine_per_frame: bool = Field(
        default=False,
        description=(
            "Re-measure a detected mark's shape at the source's own frame rate "
            "instead of the 4fps detection scan, so a wipe bar is followed "
            "frame by frame. Measured on a real wipe-animated mark it paints 9% "
            "less per frame and costs 21s per region, against a 120s scan "
            "budget on a machine that loses renders to contention - so it is "
            "off unless that trade is wanted. Cropping the mark out of frame "
            "beats both and costs nothing."
        ),
    )
    source_mark_max_crop_share: float = Field(
        default=0.2,
        ge=0.0,
        le=0.5,
        description=(
            "Largest share of a frame dimension that may be cropped away to put "
            "a source mark outside the frame instead of repairing it. Cropping "
            "far enough always works, so past some point a visible repair is the "
            "better edit. Zero disables framing marks out."
        ),
    )
    vsr_clean_plate_enabled: bool = Field(
        default=False,
        description=(
            "Give VSR a still of the same region from a moment the mark is not "
            "on it, so the fill comes from real footage aligned per frame "
            "instead of being invented. There is no inpainting model installed, "
            "so without this the fill is cv2 diffusion and looks like a blur."
        ),
    )
    vsr_clean_plate_lead_seconds: float = Field(
        default=1.5,
        ge=0.1,
        le=30.0,
        description=(
            "How far before the mark appears to take the clean plate. Far "
            "enough that the mark is absent, near enough that the camera has "
            "not moved so far that alignment fails."
        ),
    )
    source_mark_cover_max_share: float = Field(
        default=0.12,
        ge=0.0,
        le=0.5,
        description=(
            "Largest share of the frame area the channel mark may be laid over "
            "to cover a repaired source mark. A plate bigger than this is a more "
            "visible edit than the crop it was meant to avoid, so a cover over "
            "the bound falls through to cropping. Measured as area rather than "
            "one dimension, because what makes a plate intrusive is how much "
            "picture it takes in both directions at once. Zero disables "
            "covering and restores crop-before-repair."
        ),
    )
    vsr_max_introduced_darkness: float = Field(
        default=0.02,
        ge=0.0,
        le=1.0,
        description=(
            "Largest share of a repaired region the fill may turn dark that the "
            "source did not have, before the repair is refused as damage. The "
            "post-render verifier cannot catch this: it matches the stored "
            "wordmark, and a blob is not that shape. Measured on the reference "
            "source, temporal background exposure scored 0.092 and the "
            "configured mode 0.000."
        ),
    )
    vsr_crop_margin_pixels: int = Field(
        default=48,
        ge=8,
        le=256,
        description="Spatial context added around each VSR removal mask.",
    )
    propainter_remote_url: HttpUrl | None = Field(
        default=None,
        description="Exact HTTPS /v1/inpaint endpoint for the trusted CUDA worker.",
    )
    propainter_remote_shared_secret: SecretStr | None = Field(
        default=None,
        description="HMAC secret used by the pipeline client to authenticate GPU jobs.",
    )
    propainter_remote_timeout_seconds: float = Field(
        default=1_900.0,
        ge=30.0,
        le=14_500.0,
        description="End-to-end timeout for one signed remote inpainting request.",
    )
    propainter_remote_max_archive_bytes: int = Field(
        default=128 * 1024 * 1024,
        ge=1 * 1024 * 1024,
        le=512 * 1024 * 1024,
        description="Maximum compressed request or response archive size.",
    )
    propainter_remote_clock_skew_seconds: int = Field(
        default=300,
        ge=30,
        le=900,
        description="Maximum accepted HMAC timestamp age on the GPU worker.",
    )
    gpu_tunnel_enabled: bool = Field(
        default=False,
        description=(
            "Reach a loopback remote-inpainting URL through a managed SSH local forward."
        ),
    )
    gpu_tunnel_ssh_bin: str = Field(
        default="ssh",
        min_length=1,
        description="OpenSSH client executable used for the managed GPU tunnel.",
    )
    gpu_tunnel_ssh_host: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description="Trusted GPU host name or public IP used by the SSH tunnel.",
    )
    gpu_tunnel_ssh_port: int = Field(
        default=22,
        ge=1,
        le=65_535,
        description="External SSH port assigned to the GPU host.",
    )
    gpu_tunnel_ssh_user: str = Field(
        default="root",
        pattern=r"^[a-z_][a-z0-9_-]{0,31}$",
        description="Remote operating-system account used for SSH forwarding.",
    )
    gpu_tunnel_identity_file: Path | None = Field(
        default=None,
        description="Private SSH identity dedicated to the GPU host.",
    )
    gpu_tunnel_known_hosts_file: Path = Field(
        default=Path("~/.ssh/known_hosts"),
        description="Pinned OpenSSH known-hosts database used by the GPU tunnel.",
    )
    gpu_tunnel_local_port: int = Field(
        default=8765,
        ge=1,
        le=65_535,
        description="Mac loopback port forwarded to the private GPU worker.",
    )
    gpu_tunnel_remote_port: int = Field(
        default=8765,
        ge=1,
        le=65_535,
        description="GPU-host loopback port where gpu_worker.py listens.",
    )
    gpu_tunnel_startup_timeout_seconds: float = Field(
        default=20.0,
        ge=2.0,
        le=120.0,
        description="Maximum time allowed for SSH authentication and port forwarding.",
    )
    gpu_worker_shared_secret: SecretStr | None = Field(
        default=None,
        description="HMAC secret accepted by the standalone GPU worker server.",
    )
    gpu_worker_work_dir: Path = Field(
        default=Path("runs/gpu-worker"),
        description="Private temporary root used for one GPU inference job at a time.",
    )
    gpu_worker_bind_host: str = Field(
        default="127.0.0.1",
        min_length=1,
        max_length=255,
        description="Worker bind address; use a TLS reverse proxy for remote access.",
    )
    gpu_worker_port: int = Field(
        default=8765,
        ge=1,
        le=65_535,
        description="TCP port for the standalone GPU worker HTTP server.",
    )
    gpu_worker_idle_exit_seconds: float = Field(
        default=900.0,
        ge=0,
        description="Idle time after which the remote GPU worker exits so a rented pod "
        "stops billing; zero disables the self-exit.",
    )
    render_audio_normalization_enabled: bool = Field(
        default=True,
        description=(
            "Normalize final source audio locally after rendering for consistent "
            "short-form playback volume."
        ),
    )
    render_audio_target_lufs: float = Field(
        default=-16.0,
        ge=-24.0,
        le=-12.0,
        description="Integrated loudness target used by the local FFmpeg pass.",
    )
    render_audio_true_peak_db: float = Field(
        default=-1.5,
        ge=-3.0,
        le=-0.1,
        description="Maximum true peak used by the local FFmpeg loudness pass.",
    )
    render_audio_loudness_range: float = Field(
        default=11.0,
        ge=1.0,
        le=20.0,
        description="Target loudness range used by the local FFmpeg pass.",
    )

    uptime_ping_base_url: SecretStr | None = Field(
        default=None,
        description=(
            "Base URL of an external dead-man's-switch monitor. The supervisor "
            "appends its route slug and posts one beat per cycle, so the "
            "monitor can alert on the silence a stopped Mac cannot report."
        ),
    )

    telegram_bot_token: SecretStr | None = Field(
        default=None,
        description="Telegram bot token used by the human approval service.",
    )
    telegram_chat_id: SecretStr | None = Field(
        default=None,
        description="Telegram chat ID that receives approval requests.",
    )
    telegram_allowed_user_ids: Annotated[frozenset[int], NoDecode] = Field(
        default_factory=frozenset,
        description="Telegram user IDs allowed to approve or reject videos.",
    )
    telegram_api_base_url: HttpUrl = Field(
        default="https://api.telegram.org",
        description="Base URL for Telegram Bot API calls.",
    )
    telegram_poll_timeout_seconds: int = Field(
        default=25,
        ge=1,
        le=50,
        description="Long-poll timeout for Telegram callback updates.",
    )
    telegram_approval_timeout_seconds: float = Field(
        default=900.0,
        gt=0,
        description="Maximum time to wait for human approval before timing out.",
    )
    approval_publish_grace_seconds: float = Field(
        default=900.0,
        ge=0,
        description="Extra supervisor budget beyond the review window so an approved "
        "upload finishes instead of being killed mid-publish.",
    )
    telegram_max_video_bytes: int = Field(
        default=50 * 1024 * 1024,
        ge=1,
        description="Maximum rendered video size sent to Telegram; larger files fail approval closed.",
    )
    telegram_poll_lock_path: Path = Field(
        default=Path("runs/.telegram-poll.lock"),
        description="Local lock preventing multiple workers from consuming one bot update stream.",
    )

    request_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        description="Default HTTP client timeout for outbound API calls.",
    )
    tiktok_upload_timeout_seconds: float = Field(
        default=300.0,
        gt=0,
        description="Write timeout for the bounded TikTok MP4 upload request.",
    )
    publisher_max_video_bytes: int = Field(
        default=500 * 1024 * 1024,
        ge=1_000_000,
        description="Maximum rendered video size accepted for approval and publishing.",
    )
    publisher_allow_test_endpoints: bool = Field(
        default=False,
        description="Allow explicit non-official publisher endpoints in hermetic tests only.",
    )

    oauth_refresh_enabled: bool = Field(
        default=False,
        description="Refresh publisher OAuth access tokens from a private token store "
        "before use; when false, publishers use the static *_ACCESS_TOKEN env values.",
    )
    oauth_token_store_path: Path = Field(
        default=Path("runs/.secrets/oauth_tokens.json"),
        description="Private 0600 JSON store of refreshable YouTube/TikTok OAuth token pairs.",
    )
    oauth_expiry_skew_seconds: int = Field(
        default=300,
        ge=0,
        le=3600,
        description="Refresh an access token this many seconds before it actually expires.",
    )
    youtube_oauth_health_enabled: bool = Field(
        default=True,
        description=(
            "Cache a secret-free channel/scope health verdict for unattended "
            "YouTube-destination supervisors."
        ),
    )
    youtube_oauth_consent_in_production: bool = Field(
        default=False,
        description=(
            "Operator attestation that the Google OAuth consent screen has been "
            "published to Production. Google does not expose this state through "
            "the token response, and Testing-mode refresh tokens can expire after "
            "seven days."
        ),
    )
    youtube_oauth_scope_verification_complete: bool = Field(
        default=False,
        description=(
            "Operator attestation that Google approved the app's requested "
            "YouTube scopes. Production audience state alone does not remove "
            "the unverified-app warning during a new authorization."
        ),
    )
    youtube_oauth_personal_use_only: bool = Field(
        default=False,
        description=(
            "Operator attestation that OAuth access is limited to the owner or "
            "fewer than 100 personally known users. Google does not review "
            "personal-use Production apps; the unverified-app warning and user "
            "cap remain, and this flag never represents scope approval."
        ),
    )
    discovery_funnel_path: Path = Field(
        default=Path("runs/discovery_funnel.sqlite"),
        description=(
            "Private SQLite ledger counting discovery outcomes per classified "
            "reason code. The per-run diagnostic is overwritten by the next "
            "cycle, so only a counted history can answer which gate is "
            "rejecting everything. Holds codes and route names, never source "
            "identifiers or log text."
        ),
    )
    youtube_oauth_health_path: Path = Field(
        default=Path("runs/youtube_oauth_health.sqlite"),
        description="Private SQLite cache containing no OAuth token material.",
    )
    youtube_oauth_health_success_ttl_seconds: int = Field(
        default=6 * 60 * 60,
        ge=15 * 60,
        le=24 * 60 * 60,
        description="Maximum age of a successful unattended OAuth health check.",
    )
    youtube_oauth_health_failure_ttl_seconds: int = Field(
        default=15 * 60,
        ge=60,
        le=6 * 60 * 60,
        description="Backoff before retrying a failed OAuth health check.",
    )

    youtube_access_token: SecretStr | None = Field(
        default=None,
        description="OAuth access token for YouTube Data API v3 publishing.",
    )
    youtube_client_id: str | None = Field(
        default=None,
        description="OAuth desktop client ID for YouTube authorization.",
    )
    youtube_client_secret: SecretStr | None = Field(
        default=None,
        description="OAuth desktop client secret for YouTube authorization.",
    )
    youtube_expected_channel_id: str | None = Field(
        default=None,
        description=(
            "Immutable YouTube channel ID that live uploads are permitted to target."
        ),
    )
    youtube_oauth_callback_port: int = Field(
        default=3456,
        ge=1024,
        le=65535,
        description="Local loopback port receiving the YouTube OAuth callback.",
    )
    youtube_oauth_callback_timeout_seconds: float = Field(
        default=300.0,
        ge=30.0,
        le=900.0,
        description="Maximum time to wait for the local YouTube OAuth callback.",
    )
    youtube_upload_base_url: HttpUrl = Field(
        default="https://www.googleapis.com/upload/youtube/v3",
        description="Base URL for YouTube resumable video uploads.",
    )
    youtube_api_base_url: HttpUrl = Field(
        default="https://www.googleapis.com/youtube/v3",
        description="Base URL for YouTube video status queries.",
    )
    youtube_analytics_base_url: HttpUrl = Field(
        default="https://youtubeanalytics.googleapis.com/v2",
        description="Official YouTube Analytics API base URL for owned-post metrics.",
    )
    youtube_performance_enabled: bool = Field(
        default=False,
        description=(
            "Collect bounded 24-hour and 72-hour metrics for pipeline-published "
            "YouTube Shorts."
        ),
    )
    youtube_derived_metrics_compliance_accepted: bool = Field(
        default=False,
        description=(
            "Operator attestation that Google accepted the YouTube Data API "
            "Additional Policy amendment covering derived Analytics and "
            "Reporting metrics. Until accepted, the pipeline stores and reports "
            "only API-provided values and suppresses ratios, scores, rankings, "
            "experiment winners, and optimization guidance derived from them."
        ),
    )
    youtube_channel_sign_off_enabled: bool = Field(
        default=False,
        description=(
            "Composite the animated channel sign-off "
            "(watermark/assets/channel-mark.webm) on YouTube renders. Off by "
            "default because the asset this fork inherited reads "
            "'MADE BY @ALCARAZATTACK'; turn it on only after the asset is "
            "replaced with Six Star's own. The subscribe cue is unaffected."
        ),
    )
    youtube_subscribe_cue_enabled: bool = Field(
        default=False,
        description=(
            "Composite the animated SUBSCRIBE pill on YouTube renders. Off by "
            "default: the owner does not want the subscribe pop-up on Six Star. "
            "TikTok renders never carry it."
        ),
    )
    youtube_channel_handle: str = Field(
        default="@S6xStar",
        pattern=r"^(@[A-Za-z0-9._-]{3,30})?$",
        description=(
            "Handle printed beside the subscribe cue on YouTube renders. Empty "
            "prints the pill alone. The fork inherited '@alcarazattack' here."
        ),
    )
    youtube_subscribe_cue_enabled_at: datetime | None = Field(
        default=datetime(2026, 8, 17, tzinfo=timezone.utc),
        description=(
            "UTC rollout instant used to compare 72-hour subscriber conversion "
            "before and after the subscribe cue. None disables the cohort readout."
        ),
    )
    youtube_subscribe_cue_minimum_posts: int = Field(
        default=10,
        ge=2,
        le=100,
        description="Post-change 72-hour observations required before reporting a result.",
    )
    youtube_performance_min_account_posts: int = Field(
        default=5,
        ge=2,
        le=100,
        description=(
            "Comparable 72-hour observations required for each source account "
            "before owned-post results can influence source ranking."
        ),
    )
    youtube_performance_ledger_path: Path = Field(
        default=Path("runs/youtube_performance.sqlite"),
        description="Private SQLite store for owned-post performance snapshots.",
    )
    youtube_data_lifecycle_receipt_path: Path = Field(
        default=Path("runs/youtube_data_lifecycle.json"),
        description=(
            "Private receipt for the last YouTube authorization, video-existence, "
            "and retention reconciliation."
        ),
    )
    youtube_data_lifecycle_interval_days: int = Field(
        default=30,
        ge=1,
        le=30,
        description="Maximum days between YouTube API data lifecycle checks.",
    )
    creative_experiment_enabled: bool = Field(
        default=False,
        description=(
            "Deterministically compare the normal highlight edit with a grounded "
            "analysis-callout variant and track settled owned-post outcomes."
        ),
    )
    youtube_transformative_analysis_required: bool = Field(
        default=False,
        description=(
            "Make grounded analysis edits the YouTube default. When the creative "
            "experiment is enabled, its pre-registered highlight control remains "
            "eligible until both variants reach the configured evidence floor."
        ),
    )
    creative_experiment_id: str = Field(
        default="analysis-edit-v1",
        min_length=1,
        max_length=64,
        pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$",
        description="Stable identifier binding assignments to one creative hypothesis.",
    )
    creative_analysis_variant_share: float = Field(
        default=0.5,
        gt=0.0,
        lt=1.0,
        description="Deterministic share of eligible sources assigned to analysis edits.",
    )
    creative_experiment_ledger_path: Path = Field(
        default=Path("runs/creative_experiments.sqlite"),
        description="Private SQLite ledger for creative variants and 72-hour outcomes.",
    )
    creative_experiment_minimum_posts_per_variant: int = Field(
        default=10,
        ge=2,
        le=100,
        description="Settled posts per variant required before reporting a winner.",
    )
    creative_subscriber_conversion_target: float = Field(
        default=0.0006,
        ge=0.0,
        le=0.1,
        description="Subscriber-per-view target used by experiment reporting.",
    )
    creative_retention_guardrail: float = Field(
        default=0.75,
        ge=0.0,
        le=2.0,
        description="Average-view-percentage guardrail expressed as a fraction.",
    )
    youtube_performance_poll_interval_seconds: float = Field(
        default=3600.0,
        ge=300.0,
        le=86_400.0,
        description="Minimum delay between supervised performance collection checks.",
    )
    youtube_performance_max_items_per_poll: int = Field(
        default=20,
        ge=1,
        le=50,
        description="Maximum due YouTube observations collected in one bounded pass.",
    )
    youtube_privacy_status: Literal["private", "unlisted", "public"] = Field(
        default="private",
        description="Visibility for a YouTube upload; private is the safe canary default.",
    )
    youtube_playlist_id_next_gen: str | None = Field(
        default=None,
        description=(
            "Playlist ID for 'Next Gen: Alcaraz, Sinner, Rune'. Unset means the "
            "pipeline uploads without filing the video."
        ),
    )
    youtube_playlist_filing_enabled: bool = Field(
        default=False,
        description=(
            "Request the optional youtube.force-ssl OAuth scope and file uploads "
            "into configured playlists. Keep disabled unless playlist filing is "
            "worth the additional write permission."
        ),
    )
    youtube_playlist_id_goat_moments: str | None = Field(
        default=None,
        description=(
            "Playlist ID for 'GOAT Moments: Federer, Nadal, Djokovic'. Unset "
            "means the pipeline uploads without filing the video."
        ),
    )
    youtube_credit_line: str = Field(
        default="",
        max_length=200,
        description=(
            "Deprecated compatibility setting. YouTube courtesy credit is now "
            "derived from the selected source and grant attribution stays separate."
        ),
    )
    youtube_default_language: str = Field(
        default="en-US",
        max_length=10,
        description=(
            "BCP-47 tag published as the video's language and its title and "
            "description language."
        ),
    )
    youtube_category_id: str = Field(
        default="20",
        pattern=r"^[0-9]{1,3}$",
        description=(
            "YouTube video category sent with every upload. 20 is Gaming, which "
            "is what GTA 6 gameplay Shorts are; the tennis pipeline this was "
            "forked from used 17 (Sports)."
        ),
    )
    youtube_license: Literal["youtube", "creativeCommon"] = Field(
        default="youtube",
        description="License applied to uploads; 'youtube' is the Standard YouTube License.",
    )
    youtube_embeddable: bool = Field(
        default=True,
        description="Whether uploads permit embedding on other sites.",
    )
    youtube_contains_synthetic_media: bool = Field(
        default=False,
        description=(
            "YouTube's altered-or-synthetic-content disclosure. The pipeline cuts "
            "and captions real footage rather than generating it, so this is False; "
            "set it True if a run ever introduces generated video or audio."
        ),
    )
    youtube_chunk_size_bytes: int = Field(
        default=8 * 1024 * 1024,
        ge=256 * 1024,
        description="Chunk size used for YouTube resumable video upload PUTs.",
    )
    youtube_upload_host_suffixes: Annotated[frozenset[str], NoDecode] = Field(
        default_factory=lambda: frozenset({"googleapis.com"}),
        description="Trusted hosts allowed to receive YouTube media and bearer tokens.",
    )
    youtube_processing_timeout_seconds: float = Field(
        default=600.0,
        gt=0,
        description="Maximum time to wait for YouTube to finish processing an upload.",
    )
    youtube_processing_poll_interval_seconds: float = Field(
        default=5.0,
        ge=1.0,
        le=30.0,
        description="Delay between YouTube processing status requests.",
    )

    tiktok_access_token: SecretStr | None = Field(
        default=None,
        description="OAuth access token for TikTok Content Posting API.",
    )
    tiktok_client_key: str | None = Field(
        default=None,
        description="TikTok developer app client key used for desktop OAuth.",
    )
    tiktok_client_secret: SecretStr | None = Field(
        default=None,
        description="TikTok developer app client secret used for desktop OAuth.",
    )
    tiktok_oauth_redirect_uri: str = Field(
        default="http://127.0.0.1:3455/callback/",
        description="Registered loopback or trusted tunnel redirect for TikTok OAuth.",
    )
    tiktok_oauth_callback_port: int = Field(
        default=3455,
        ge=1024,
        le=65535,
        description="Local loopback port receiving a trusted tunneled OAuth callback.",
    )
    tiktok_oauth_callback_timeout_seconds: float = Field(
        default=300.0,
        ge=30.0,
        le=900.0,
        description="Maximum time to wait for the local TikTok OAuth callback.",
    )
    tiktok_api_base_url: HttpUrl = Field(
        default="https://open.tiktokapis.com",
        description="Base URL for TikTok Content Posting API.",
    )
    tiktok_publish_path: str = Field(
        default="/v2/post/publish/video/init/",
        description="Endpoint path for TikTok video publish initialization.",
    )
    tiktok_inbox_publish_path: str = Field(
        default="/v2/post/publish/inbox/video/init/",
        description="Endpoint path for uploading to the creator's TikTok inbox.",
    )
    tiktok_creator_info_path: str = Field(
        default="/v2/post/publish/creator_info/query/",
        description="Endpoint path for current TikTok account publishing permissions.",
    )
    tiktok_publish_status_path: str = Field(
        default="/v2/post/publish/status/fetch/",
        description="Endpoint path used to poll TikTok processing and moderation status.",
    )
    tiktok_video_query_path: str = Field(
        default="/v2/video/query/",
        description="Endpoint path used to resolve a confirmed TikTok share URL.",
    )
    tiktok_upload_host_suffixes: Annotated[frozenset[str], NoDecode] = Field(
        default_factory=lambda: frozenset({"tiktokapis.com"}),
        description="Trusted host suffixes accepted for TikTok pre-signed media uploads.",
    )
    tiktok_publish_status_timeout_seconds: float = Field(
        default=600.0,
        gt=0,
        description="Maximum time to wait for TikTok processing and moderation.",
    )
    tiktok_publish_poll_interval_seconds: float = Field(
        default=5.0,
        ge=2.0,
        le=30.0,
        description="Delay between TikTok status requests, respecting rate limits.",
    )
    tiktok_publish_enabled: bool = Field(
        default=False,
        description="Gate live TikTok publishing until the FILE_UPLOAD flow is verified "
        "with real credentials; when false a live TikTok target fails fast.",
    )
    tiktok_privacy_level: TikTokPrivacyLevel = Field(
        default=TikTokPrivacyLevel.SELF_ONLY,
        description="Explicit privacy choice shown at approval and validated against creator info.",
    )
    tiktok_post_options_confirmed: bool = Field(
        default=False,
        description="Explicit per-run confirmation that the displayed TikTok post choices were selected.",
    )
    tiktok_client_audited: bool = Field(
        default=False,
        description="Whether TikTok has approved the client for non-private Direct Post visibility.",
    )
    tiktok_draft_route_enabled: bool = Field(
        default=False,
        description="Upload to the creator's TikTok inbox instead of publishing directly. "
        "The inbox endpoint is not audit-gated, because a human finishes the post - "
        "which also means the caption, privacy and attribution are theirs to set.",
    )
    tiktok_handoff_reminder_enabled: bool = Field(
        default=True,
        description=(
            "Send bounded Telegram reminders while an approved Inbox upload still "
            "requires the creator's final publication action."
        ),
    )
    tiktok_handoff_first_reminder_seconds: int = Field(
        default=15 * 60,
        ge=5 * 60,
        le=24 * 60 * 60,
        description="Age of an Inbox handoff before its first operator reminder.",
    )
    tiktok_handoff_repeat_reminder_seconds: int = Field(
        default=60 * 60,
        ge=15 * 60,
        le=7 * 24 * 60 * 60,
        description="Minimum interval between reminders for the same Inbox handoff.",
    )
    tiktok_handoff_sla_seconds: int = Field(
        default=60 * 60,
        ge=5 * 60,
        le=7 * 24 * 60 * 60,
        description="Target time for the creator to finish an approved Inbox upload.",
    )
    tiktok_handoff_expiry_seconds: int = Field(
        default=7 * 24 * 60 * 60,
        ge=24 * 60 * 60,
        le=30 * 24 * 60 * 60,
        description=(
            "Age after which an unresolved Inbox handoff is closed as expired while "
            "its source remains blocked from reuse."
        ),
    )
    tiktok_allow_comment: bool = Field(
        default=False,
        description="Request comments when the current creator account allows them.",
    )
    tiktok_allow_duet: bool = Field(
        default=False,
        description="Request Duets when the current creator account allows them.",
    )
    tiktok_allow_stitch: bool = Field(
        default=False,
        description="Request Stitches when the current creator account allows them.",
    )
    tiktok_commercial_content_disclosure: bool = Field(
        default=False,
        description="Declare that this run contains commercial content.",
    )
    tiktok_brand_organic_toggle: bool = Field(
        default=False,
        description="Declare promotional content for the publisher's own brand.",
    )
    tiktok_brand_content_toggle: bool = Field(
        default=False,
        description="Declare paid third-party branded content.",
    )
    tiktok_ai_generated_content: bool = Field(
        default=False,
        description=(
            "Declare AI-generated video content in TikTok post_info; this must "
            "match the creator's per-run review choice."
        ),
    )
    source_rights_confirmed: bool = Field(
        default=False,
        description="Explicit operator confirmation that source footage/audio may be republished.",
    )
    channel_monetized: bool = Field(
        default=True,
        description=(
            "Whether the destination channel earns money from its uploads. Defaults "
            "to true so that a missing setting keeps the commercial-use requirement."
        ),
    )
    source_noncommercial_grants_allowed: bool = Field(
        default=False,
        description=(
            "Accept rights grants that withhold commercial use. Only valid while "
            "CHANNEL_MONETIZED=false; the GTA footage this channel reposts is covered "
            "for non-commercial fan use only."
        ),
    )
    destination_territory: str = Field(
        default="cyprus",
        min_length=1,
        max_length=100,
        description="Territory where publication rights must be valid.",
    )
    approved_source_accounts: Annotated[frozenset[str], NoDecode] = Field(
        default_factory=frozenset,
        description="Source accounts for which the operator has documented reuse rights.",
    )
    allow_public_posts: bool = Field(
        default=False,
        description="Master opt-in for public/non-private visibility. When false, every "
        "live post is forced to a private/unlisted (YouTube) or SELF_ONLY (TikTok) "
        "audience.",
    )
    publisher_require_private_first_post: bool = Field(
        default=True,
        description=(
            "Require the first ledger-tracked post to each platform to use a safe "
            "private audience. Disable only after separately verifying an established "
            "destination and explicitly enabling public posts."
        ),
    )

    @property
    def rights_require_commercial_use(self) -> bool:
        """Whether a rights grant must allow commercial use to be usable."""

        return not (
            self.source_noncommercial_grants_allowed and not self.channel_monetized
        )

    @property
    def use_mock_scraper(self) -> bool:
        """Resolve scraper mock behavior from service override or global default."""

        return self.mock_mode if self.mock_scraper is None else self.mock_scraper

    @property
    def use_mock_strategist(self) -> bool:
        """Resolve strategist mock behavior from service override or global default."""

        return self.mock_mode if self.mock_strategist is None else self.mock_strategist

    @property
    def use_mock_renderer(self) -> bool:
        """Resolve renderer mock behavior from service override or global default."""

        return self.mock_mode if self.mock_renderer is None else self.mock_renderer

    @property
    def use_mock_telegram(self) -> bool:
        """Resolve Telegram mock behavior from service override or global default."""

        return self.mock_mode if self.mock_telegram is None else self.mock_telegram

    @property
    def use_mock_optimizer(self) -> bool:
        """Resolve optimizer mock behavior from service override or global default."""

        return self.mock_mode if self.mock_optimizer is None else self.mock_optimizer

    def uses_anthropic_api(self) -> bool:
        """Whether a run on this configuration can make a billed Claude call."""

        text = self.llm_provider == "anthropic" and (
            not self.use_mock_strategist or not self.use_mock_optimizer
        )
        vision = (
            self.source_vision_provider == "anthropic" and self.source_vision_enabled
        ) or self.gta_clip_check_enabled
        # The metadata engine's writer runs inside the live optimizer.
        writer = bool(self.metadata_writer_claude_routes) and not self.use_mock_optimizer
        return text or vision or writer

    @property
    def use_mock_publisher(self) -> bool:
        """Resolve publisher mock behavior from service override or global default."""

        return self.mock_mode if self.mock_publisher is None else self.mock_publisher

    def uses_local_youtube_discovery(self, platform: Platform) -> bool:
        """Return whether this route discovers YouTube metadata with local yt-dlp."""

        return (
            platform == Platform.YOUTUBE_SHORTS
            and self.youtube_discovery_provider == "yt_dlp"
        )

    def uses_local_tiktok_discovery(self, platform: Platform) -> bool:
        """Return whether this route discovers TikTok metadata with local yt-dlp."""

        return (
            platform == Platform.TIKTOK
            and self.tiktok_discovery_provider == "yt_dlp"
        )

    def discovery_may_use_paid_provider(self, platform: Platform) -> bool:
        """Return whether discovery can make a credentialed provider request."""

        if self.uses_local_youtube_discovery(platform):
            return self.youtube_apify_fallback_enabled
        if self.uses_local_tiktok_discovery(platform):
            return False
        return True

    @field_validator("telegram_allowed_user_ids", mode="before")
    @classmethod
    def parse_telegram_allowed_user_ids(cls, value: object) -> object:
        """Accept comma-separated Telegram user IDs from environment variables."""

        if value is None or value == "":
            return frozenset()
        if isinstance(value, str):
            return frozenset(
                int(part.strip())
                for part in value.split(",")
                if part.strip()
            )
        return value

    @field_validator("tiktok_account_sec_uids", mode="before")
    @classmethod
    def parse_tiktok_account_sec_uids(cls, value: object) -> object:
        """Accept handle=secUid pairs and reject anything that is not one."""

        if value is None or value == "":
            return {}
        if isinstance(value, str):
            pairs = [part.strip() for part in value.split(",") if part.strip()]
            value = dict(pair.partition("=")[::2] for pair in pairs)
        if not isinstance(value, dict):
            return value
        parsed: dict[str, str] = {}
        for raw_handle, raw_sec_uid in value.items():
            handle = str(raw_handle).strip().lstrip("@").casefold()
            sec_uid = str(raw_sec_uid).strip()
            if TIKTOK_SEC_UID_HANDLE_PATTERN.fullmatch(handle) is None:
                raise ValueError(f"TIKTOK_ACCOUNT_SEC_UIDS has an invalid handle: {handle!r}")
            if TIKTOK_SEC_UID_PATTERN.fullmatch(sec_uid) is None:
                raise ValueError(f"TIKTOK_ACCOUNT_SEC_UIDS has an invalid secUid for @{handle}")
            parsed[handle] = sec_uid
        return parsed

    @field_validator("youtube_search_queries", mode="before")
    @classmethod
    def parse_youtube_search_queries(cls, value: object) -> object:
        """Accept a pipe-separated query list without invoking JSON decoding."""

        if isinstance(value, str):
            return tuple(part.strip() for part in value.split("|") if part.strip())
        return value

    @field_validator(
        "competitor_intelligence_channels",
        "competitor_quality_reference_channels",
        mode="before",
    )
    @classmethod
    def parse_competitor_intelligence_channels(cls, value: object) -> object:
        """Accept a pipe-separated handle list, with or without the @ prefix."""

        if isinstance(value, str):
            return tuple(
                part.strip().lstrip("@") for part in value.split("|") if part.strip()
            )
        return value

    @field_validator(
        "competitor_intelligence_channels",
        "competitor_quality_reference_channels",
    )
    @classmethod
    def validate_competitor_intelligence_channels(
        cls,
        value: tuple[str, ...],
    ) -> tuple[str, ...]:
        """Reject anything that is not a plain YouTube handle.

        These are interpolated into a URL handed to a subprocess, so a handle
        carrying a slash or a scheme could redirect the fetch somewhere else.
        """

        if len(value) > 50:
            raise ValueError("COMPETITOR_INTELLIGENCE_CHANNELS allows at most 50 handles")
        normalized = tuple(dict.fromkeys(value))
        for handle in normalized:
            if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", handle):
                raise ValueError(
                    "COMPETITOR_INTELLIGENCE_CHANNELS entries must be plain "
                    "YouTube handles"
                )
        return normalized

    @field_validator("trend_intelligence_queries", mode="before")
    @classmethod
    def parse_trend_intelligence_queries(cls, value: object) -> object:
        """Accept a pipe-separated bounded trend-query list from the environment."""

        if isinstance(value, str):
            return tuple(part.strip() for part in value.split("|") if part.strip())
        return value

    @field_validator("trend_intelligence_queries")
    @classmethod
    def validate_trend_intelligence_queries(
        cls,
        value: tuple[str, ...],
    ) -> tuple[str, ...]:
        """Reject unsafe or unbounded trend-search input."""

        if not 1 <= len(value) <= 5:
            raise ValueError(
                "TREND_INTELLIGENCE_QUERIES must contain one to five queries"
            )
        pattern = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 &'.,+\-]{2,100}$")
        normalized = tuple(dict.fromkeys(query.strip() for query in value))
        if len(normalized) != len(value):
            raise ValueError("TREND_INTELLIGENCE_QUERIES must not contain duplicates")
        if any(pattern.fullmatch(query) is None for query in normalized):
            raise ValueError(
                "TREND_INTELLIGENCE_QUERIES must use safe ASCII search characters"
            )
        return normalized

    @field_validator("youtube_search_queries")
    @classmethod
    def validate_youtube_search_queries(
        cls,
        value: tuple[str, ...],
    ) -> tuple[str, ...]:
        """Keep local search bounded and reject extractor-like or control input."""

        if not 1 <= len(value) <= 5:
            raise ValueError("YOUTUBE_SEARCH_QUERIES must contain one to five queries")
        pattern = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 &'.,+\-]{2,119}$")
        normalized = tuple(dict.fromkeys(query.strip() for query in value))
        if len(normalized) != len(value):
            raise ValueError("YOUTUBE_SEARCH_QUERIES must not contain duplicates")
        if any(pattern.fullmatch(query) is None for query in normalized):
            raise ValueError(
                "YOUTUBE_SEARCH_QUERIES must use 3-120 safe ASCII search characters"
            )
        return normalized

    @field_validator(
        "youtube_search_tournament_override",
        "youtube_search_tournament_override_year",
        "youtube_search_tournament_override_expires_at",
        mode="before",
    )
    @classmethod
    def validate_youtube_search_tournament_override(
        cls,
        value: object,
    ) -> object:
        """Normalize a safe optional override without allowing URL-like input."""

        if value is None or value == "":
            return None
        return value

    @field_validator("youtube_search_tournament_override")
    @classmethod
    def normalize_youtube_search_tournament_override(
        cls,
        value: str | None,
    ) -> str | None:
        if value is None:
            return None
        return normalize_tournament_name(value)

    @field_validator(
        "youtube_source_host_suffixes",
        "tiktok_source_host_suffixes",
        "youtube_upload_host_suffixes",
        "tiktok_upload_host_suffixes",
        "approved_source_accounts",
        "youtube_search_allowed_accounts",
        "youtube_clean_replacement_allowed_accounts",
        "source_watermark_cleanup_accounts",
        "preferred_source_accounts",
        "source_prospect_accounts",
        mode="before",
    )
    @classmethod
    def parse_host_suffixes(cls, value: object) -> object:
        """Accept comma-separated trusted hostname suffixes from environment variables."""

        if isinstance(value, str):
            return frozenset(
                part.strip().casefold().lstrip(".@")
                for part in value.split(",")
                if part.strip()
            )
        return value

    @field_validator(
        "approved_source_accounts",
        "youtube_search_allowed_accounts",
        "youtube_clean_replacement_allowed_accounts",
        "source_watermark_cleanup_accounts",
        "preferred_source_accounts",
        "source_prospect_accounts",
    )
    @classmethod
    def normalize_approved_source_accounts(
        cls,
        value: frozenset[str],
    ) -> frozenset[str]:
        return frozenset(account.casefold().lstrip("@") for account in value)

    @field_validator("metadata_writer_claude_routes", mode="before")
    @classmethod
    def parse_metadata_writer_claude_routes(cls, value: object) -> object:
        """Accept a comma-separated route list from the environment."""

        if isinstance(value, str):
            return frozenset(part.strip() for part in value.split(",") if part.strip())
        return value

    @field_validator("metadata_writer_claude_routes")
    @classmethod
    def require_youtube_destination_for_writer_routes(
        cls,
        value: frozenset[PipelineRoute],
    ) -> frozenset[PipelineRoute]:
        if PipelineRoute.YOUTUBE_TO_TIKTOK in value:
            raise ValueError(
                "METADATA_WRITER_CLAUDE_ROUTES may only name routes that publish to "
                "YouTube; youtube_to_tiktok publishes to TikTok"
            )
        return value

    @field_validator("propainter_commercial_license_reference", mode="before")
    @classmethod
    def normalize_propainter_license_reference(cls, value: object) -> object:
        if value is None:
            return None
        normalized = str(value).strip()
        return normalized or None

    @field_validator("vsr_license_reference", mode="before")
    @classmethod
    def normalize_vsr_license_reference(cls, value: object) -> object:
        if value is None:
            return None
        normalized = str(value).strip()
        return normalized or None

    @field_validator("youtube_expected_channel_id", mode="before")
    @classmethod
    def normalize_youtube_expected_channel_id(cls, value: object) -> object:
        if value is None:
            return None
        normalized = str(value).strip()
        if not normalized:
            return None
        if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", normalized) is None:
            raise ValueError(
                "YOUTUBE_EXPECTED_CHANNEL_ID must be a valid YouTube channel ID"
            )
        return normalized

    @field_validator(
        "scheduler_timezone",
        "scheduler_timezone_after_transition",
    )
    @classmethod
    def validate_scheduler_timezone(cls, value: str | None) -> str | None:
        """Require a real IANA timezone so DST cannot shift the schedule."""

        if value is None:
            return None
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(
                "scheduler timezones must be valid IANA timezone names"
            ) from None
        return value

    @field_validator(
        "propainter_remote_url",
        "propainter_remote_shared_secret",
        "gpu_tunnel_ssh_host",
        "gpu_tunnel_identity_file",
        "gpu_worker_shared_secret",
        mode="before",
    )
    @classmethod
    def normalize_optional_gpu_worker_values(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator(
        "scraper_api_key",
        "telegram_bot_token",
        "telegram_chat_id",
        "youtube_access_token",
        "youtube_client_secret",
        "tiktok_access_token",
        "tiktok_client_secret",
        mode="before",
    )
    @classmethod
    def normalize_optional_credentials(cls, value: object) -> object:
        """Collapse a blank credential to None so SecretStr can never wrap "".

        A SecretStr around an empty string is truthy, so leaving the blank in
        place would turn "credential missing" into "credential present" for
        every gate that tests these fields.
        """

        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator(
        "anthropic_text_model", "anthropic_vision_model", "gta_clip_check_model"
    )
    @classmethod
    def validate_anthropic_model(cls, value: str) -> str:
        """Refuse a model the spend guard has no pinned price for."""

        from services.api_spend import PRICING

        if value not in PRICING:
            raise ValueError(
                f"{value!r} has no pinned price; known models: {sorted(PRICING)}"
            )
        return value

    @model_validator(mode="after")
    def validate_anthropic_budgets(self) -> "Settings":
        """Keep the per-run ceiling inside the day and the day inside the month."""

        if self.anthropic_daily_budget_usd > self.anthropic_monthly_budget_usd:
            raise ValueError(
                "ANTHROPIC_DAILY_BUDGET_USD must not exceed ANTHROPIC_MONTHLY_BUDGET_USD"
            )
        if self.anthropic_run_budget_usd > self.anthropic_daily_budget_usd:
            raise ValueError(
                "ANTHROPIC_RUN_BUDGET_USD must not exceed ANTHROPIC_DAILY_BUDGET_USD"
            )
        return self

    @field_validator("tiktok_oauth_redirect_uri")
    @classmethod
    def validate_tiktok_oauth_redirect_uri(cls, value: str) -> str:
        """Constrain OAuth callbacks to loopback or Cloudflare Quick Tunnels."""

        try:
            parsed = urlsplit(value)
            port = parsed.port
        except (TypeError, ValueError):
            raise ValueError("TIKTOK_OAUTH_REDIRECT_URI is invalid") from None
        common_shape_is_safe = (
            parsed.username is None
            and parsed.password is None
            # A project page is served under its repository name, so the
            # callback cannot sit at the root. The suffix is what matters; ".."
            # is refused outright so a traversal cannot wear a callback's name.
            and parsed.path.endswith("/callback/")
            and ".." not in parsed.path
            and not parsed.query
            and not parsed.fragment
        )
        is_loopback = (
            parsed.scheme == "http"
            and parsed.hostname == "127.0.0.1"
            and port is not None
        )
        is_cloudflare_quick_tunnel = (
            parsed.scheme == "https"
            and parsed.hostname is not None
            and parsed.hostname.endswith(".trycloudflare.com")
            and port in {None, 443}
        )
        # TikTok's Content Posting API requires https and rejects localhost,
        # 127.0.0.1 and *.local, so the loopback shape cannot serve that route;
        # and a Cloudflare *quick* tunnel takes a new random hostname on every
        # start, so a registered one rots. A static page the operator publishes
        # is the only shape that is both accepted and durable.
        is_operator_static_page = (
            parsed.scheme == "https"
            and parsed.hostname is not None
            and parsed.hostname.endswith(".github.io")
            and port in {None, 443}
        )
        if not common_shape_is_safe or not (
            is_loopback or is_cloudflare_quick_tunnel or is_operator_static_page
        ):
            raise ValueError(
                "TIKTOK_OAUTH_REDIRECT_URI must be a loopback callback, a "
                "trusted https://*.trycloudflare.com/callback/ URL, or an "
                "https://*.github.io/.../callback/ page you publish"
            )
        return value

    @field_validator("telegram_api_base_url", "apify_api_base_url")
    @classmethod
    def validate_pinned_api_base_url(
        cls,
        value: HttpUrl,
        info: ValidationInfo,
    ) -> HttpUrl:
        """Pin the two base URLs that carry a credential in their own request path."""

        official_hosts = {
            "telegram_api_base_url": "api.telegram.org",
            "apify_api_base_url": "api.apify.com",
        }
        official_host = official_hosts[str(info.field_name)]
        if value.scheme != "https" or value.host != official_host:
            raise ValueError(
                f"{str(info.field_name).upper()} must use the official "
                f"https://{official_host} host"
            )
        return value

    @model_validator(mode="after")
    def validate_live_runtime_safety(self) -> "Settings":
        """Reject mock/live combinations that can bypass the human gate."""

        if (
            self.scheduler_posting_window_enabled
            and self.scheduler_posting_window_start
            == self.scheduler_posting_window_end
        ):
            raise ValueError(
                "SCHEDULER_POSTING_WINDOW_START and "
                "SCHEDULER_POSTING_WINDOW_END must differ"
            )
        unknown_weekdays = set(self.scheduler_posting_windows_by_weekday) - set(
            SCHEDULER_WEEKDAYS
        )
        if unknown_weekdays:
            raise ValueError(
                "SCHEDULER_POSTING_WINDOWS_BY_WEEKDAY keys must be mon..sun; "
                f"unknown: {', '.join(sorted(unknown_weekdays))}"
            )
        equal_windows = sorted(
            weekday
            for weekday, (start, end) in (
                self.scheduler_posting_windows_by_weekday.items()
            )
            if start == end
        )
        if equal_windows:
            raise ValueError(
                "weekday posting-window start and end must differ: "
                + ", ".join(equal_windows)
            )
        if self.candidate_queue_enabled and not self.scheduler_posting_window_enabled:
            raise ValueError(
                "CANDIDATE_QUEUE_ENABLED=true requires "
                "SCHEDULER_POSTING_WINDOW_ENABLED=true"
            )
        if self.creative_experiment_enabled and not self.youtube_performance_enabled:
            raise ValueError(
                "CREATIVE_EXPERIMENT_ENABLED=true requires "
                "YOUTUBE_PERFORMANCE_ENABLED=true"
            )
        if (
            self.candidate_queue_enabled
            and self.candidate_preparation_window_start
            == self.scheduler_posting_window_end
        ):
            raise ValueError(
                "CANDIDATE_PREPARATION_WINDOW_START must differ from "
                "SCHEDULER_POSTING_WINDOW_END"
            )
        # The ceiling always still applies to at least the backup tier and to
        # every search-discovered source, so a floor at or above it would leave
        # those pools permanently empty. Fail closed at startup rather than
        # discovering it as a silent nightly no-candidate run.
        if self.source_min_age_days >= self.max_source_age_days:
            raise ValueError(
                "SOURCE_MIN_AGE_DAYS must be less than MAX_SOURCE_AGE_DAYS "
                f"({self.source_min_age_days:g} >= {self.max_source_age_days:g}); "
                "no source could ever fall inside the eligible age window"
            )
        # The provider window is the real ceiling on a paid route: the Apify
        # actor is asked for posts no older than APIFY_OLDEST_POST_AGE_DAYS, so
        # a floor at or above it leaves an empty window even though the floor is
        # below MAX_SOURCE_AGE_DAYS.
        if self.source_min_age_days >= self.apify_oldest_post_age_days and any(
            self.discovery_may_use_paid_provider(platform)
            for platform in (Platform.YOUTUBE_SHORTS, Platform.TIKTOK)
        ):
            raise ValueError(
                "SOURCE_MIN_AGE_DAYS must be less than APIFY_OLDEST_POST_AGE_DAYS "
                f"({self.source_min_age_days:g} >= {self.apify_oldest_post_age_days:g}) "
                "when a paid discovery provider is reachable; the actor would only "
                "ever return posts the age floor holds back"
            )

        if (
            self.source_registry_enabled
            and self.tiktok_discovery_provider != "yt_dlp"
        ):
            raise ValueError(
                "SOURCE_REGISTRY_ENABLED=true requires "
                "TIKTOK_DISCOVERY_PROVIDER=yt_dlp"
            )

        if self.environment == "production":
            if self.mock_mode:
                raise ValueError(
                    "ENVIRONMENT=production requires MOCK_MODE=false"
                )
            mocked_services = [
                name
                for name, mocked in (
                    ("scraper", self.use_mock_scraper),
                    ("strategist", self.use_mock_strategist),
                    ("renderer", self.use_mock_renderer),
                    ("telegram", self.use_mock_telegram),
                    ("optimizer", self.use_mock_optimizer),
                    ("publisher", self.use_mock_publisher),
                )
                if mocked
            ]
            if mocked_services:
                raise ValueError(
                    "ENVIRONMENT=production requires all service mocks to be disabled; "
                    f"mocked services: {', '.join(mocked_services)}"
                )

        if (
            self.trend_intelligence_external_search_enabled
            and not self.trend_intelligence_enabled
        ):
            raise ValueError(
                "TREND_INTELLIGENCE_EXTERNAL_SEARCH_ENABLED=true requires "
                "TREND_INTELLIGENCE_ENABLED=true"
            )
        if (
            self.trend_intelligence_external_search_enabled
            and self.youtube_discovery_provider != "yt_dlp"
        ):
            raise ValueError(
                "TREND_INTELLIGENCE_EXTERNAL_SEARCH_ENABLED=true requires "
                "YOUTUBE_DISCOVERY_PROVIDER=yt_dlp"
            )

        if (
            self.youtube_apify_fallback_enabled
            and self.scraper_provider != "apify"
        ):
            raise ValueError(
                "YOUTUBE_APIFY_FALLBACK_ENABLED=true requires SCRAPER_PROVIDER=apify"
            )

        if (
            self.youtube_search_fallback_enabled
            and self.youtube_discovery_provider != "yt_dlp"
        ):
            raise ValueError(
                "YOUTUBE_SEARCH_FALLBACK_ENABLED=true requires "
                "YOUTUBE_DISCOVERY_PROVIDER=yt_dlp"
            )

        if self.youtube_search_primary_enabled and not self.youtube_search_fallback_enabled:
            raise ValueError(
                "YOUTUBE_SEARCH_PRIMARY_ENABLED=true requires "
                "YOUTUBE_SEARCH_FALLBACK_ENABLED=true"
            )

        if (
            self.youtube_clean_source_substitution_enabled
            and self.youtube_discovery_provider != "yt_dlp"
        ):
            raise ValueError(
                "YOUTUBE_CLEAN_SOURCE_SUBSTITUTION_ENABLED=true requires "
                "YOUTUBE_DISCOVERY_PROVIDER=yt_dlp"
            )

        if (
            self.youtube_clean_source_substitution_enabled
            and not self.youtube_clean_replacement_allowed_accounts
        ):
            raise ValueError(
                "YOUTUBE_CLEAN_REPLACEMENT_ALLOWED_ACCOUNTS cannot be empty when "
                "clean-source substitution is enabled"
            )

        if (
            self.youtube_same_moment_match_enabled
            and not self.youtube_clean_source_substitution_enabled
        ):
            raise ValueError(
                "YOUTUBE_SAME_MOMENT_MATCH_ENABLED=true requires "
                "YOUTUBE_CLEAN_SOURCE_SUBSTITUTION_ENABLED=true"
            )

        if (
            self.youtube_official_alternative_enabled
            and not self.youtube_same_moment_match_enabled
        ):
            raise ValueError(
                "YOUTUBE_OFFICIAL_ALTERNATIVE_ENABLED=true requires "
                "YOUTUBE_SAME_MOMENT_MATCH_ENABLED=true"
            )

        same_moment_required_frames = max(
            self.youtube_same_moment_min_aligned_frames,
            math.ceil(
                self.max_source_duration_seconds
                * 2
                * self.youtube_same_moment_min_source_coverage
            ),
        )
        same_moment_available_frames = math.floor(
            self.youtube_same_moment_max_scan_seconds * 2
        )
        if (
            self.youtube_same_moment_match_enabled
            and same_moment_required_frames > same_moment_available_frames
        ):
            raise ValueError(
                "YOUTUBE_SAME_MOMENT_MAX_SCAN_SECONDS is too short for the "
                "configured alignment and source-coverage requirements"
            )

        override_values = (
            self.youtube_search_tournament_override,
            self.youtube_search_tournament_override_year,
            self.youtube_search_tournament_override_expires_at,
        )
        if any(value is not None for value in override_values) and not all(
            value is not None for value in override_values
        ):
            raise ValueError(
                "YOUTUBE_SEARCH_TOURNAMENT_OVERRIDE requires matching "
                "OVERRIDE_YEAR and OVERRIDE_EXPIRES_AT values"
            )
        if self.youtube_search_tournament_override_expires_at is not None:
            expires_at = self.youtube_search_tournament_override_expires_at
            if expires_at.tzinfo is None:
                raise ValueError(
                    "YOUTUBE_SEARCH_TOURNAMENT_OVERRIDE_EXPIRES_AT must include "
                    "a timezone"
                )
            if expires_at <= datetime.now(timezone.utc):
                raise ValueError("YOUTUBE_SEARCH_TOURNAMENT_OVERRIDE has expired")

        transition_values = (
            self.scheduler_timezone_after_transition,
            self.scheduler_timezone_transition_at,
        )
        if any(value is not None for value in transition_values) and not all(
            value is not None for value in transition_values
        ):
            raise ValueError(
                "SCHEDULER_TIMEZONE_AFTER_TRANSITION and "
                "SCHEDULER_TIMEZONE_TRANSITION_AT must be configured together"
            )
        if self.scheduler_timezone_transition_at is not None:
            if self.scheduler_timezone_transition_at.tzinfo is None:
                raise ValueError(
                    "SCHEDULER_TIMEZONE_TRANSITION_AT must include a timezone"
                )
            if self.scheduler_timezone_after_transition == self.scheduler_timezone:
                raise ValueError(
                    "post-transition scheduler timezone must differ from the "
                    "current timezone"
                )

        if self.use_mock_telegram and not self.use_mock_publisher:
            raise ValueError(
                "MOCK_TELEGRAM=true cannot be combined with MOCK_PUBLISHER=false; "
                "live publishing requires a real human approval service"
            )

        if self.use_mock_renderer and not self.use_mock_publisher:
            raise ValueError(
                "MOCK_RENDERER=true cannot be combined with MOCK_PUBLISHER=false; "
                "an unvalidated mock render must never reach a live destination"
            )

        if self.source_noncommercial_grants_allowed and self.channel_monetized:
            raise ValueError(
                "SOURCE_NONCOMMERCIAL_GRANTS_ALLOWED=true requires CHANNEL_MONETIZED=false; "
                "a monetized channel needs grants that allow commercial use"
            )
        if not self.use_mock_publisher and not self.source_rights_confirmed:
            raise ValueError(
                "SOURCE_RIGHTS_CONFIRMED=true is required before live publishing"
            )
        if not self.use_mock_publisher and not self.approved_source_accounts:
            raise ValueError(
                "APPROVED_SOURCE_ACCOUNTS is required before live publishing"
            )
        if not self.use_mock_publisher:
            for field_name in (
                "youtube_source_host_suffixes",
                "tiktok_source_host_suffixes",
            ):
                if not getattr(self, field_name):
                    raise ValueError(
                        f"{field_name.upper()} cannot be emptied before live "
                        "publishing; an empty suffix set disables the host allowlist"
                    )

        if self.video_inpainting_backend in {
            "propainter_local",
            "propainter_remote",
        }:
            if not self.source_rights_confirmed:
                raise ValueError(
                    "SOURCE_RIGHTS_CONFIRMED=true is required for video inpainting"
                )
            if not self.source_watermark_cleanup_accounts:
                raise ValueError(
                    "SOURCE_WATERMARK_CLEANUP_ACCOUNTS is required for video inpainting"
                )
            if self.propainter_neighbor_length % 2:
                raise ValueError("PROPAINTER_NEIGHBOR_LENGTH must be even")
            if (
                not self.propainter_noncommercial_use_confirmed
                and not self.propainter_commercial_license_reference
            ):
                raise ValueError(
                    "acknowledge non-commercial ProPainter use or configure a commercial "
                    "license reference"
                )
            if (
                not self.use_mock_publisher
                and not self.propainter_commercial_license_reference
            ):
                raise ValueError(
                    "live publishing with ProPainter requires a commercial license reference"
                )

        if self.video_inpainting_backend == "vsr_local":
            if not self.source_rights_confirmed:
                raise ValueError(
                    "SOURCE_RIGHTS_CONFIRMED=true is required for video inpainting"
                )
            if not self.source_watermark_cleanup_accounts:
                raise ValueError(
                    "SOURCE_WATERMARK_CLEANUP_ACCOUNTS is required for video inpainting"
                )
            if (
                not self.vsr_noncommercial_use_confirmed
                and not self.vsr_license_reference
            ):
                raise ValueError(
                    "acknowledge non-commercial VSR use or configure "
                    "VSR_LICENSE_REFERENCE"
                )
            if not self.use_mock_publisher and not self.vsr_license_reference:
                raise ValueError(
                    "live publishing with VSR requires VSR_LICENSE_REFERENCE"
                )

        if self.video_inpainting_backend == "propainter_remote":
            if self.propainter_remote_url is None:
                raise ValueError(
                    "PROPAINTER_REMOTE_URL is required for remote video inpainting"
                )
            if self.propainter_remote_shared_secret is None:
                raise ValueError(
                    "PROPAINTER_REMOTE_SHARED_SECRET is required for remote video inpainting"
                )
            remote_secret = (
                self.propainter_remote_shared_secret.get_secret_value().encode("utf-8")
            )
            if len(remote_secret) < 32:
                raise ValueError(
                    "PROPAINTER_REMOTE_SHARED_SECRET must contain at least 32 bytes"
                )
            parsed_remote = urlsplit(str(self.propainter_remote_url))
            is_loopback_http = (
                parsed_remote.scheme == "http"
                and parsed_remote.hostname in {"127.0.0.1", "::1"}
            )
            loopback_http_allowed = is_loopback_http and (
                self.environment == "development" or self.gpu_tunnel_enabled
            )
            if parsed_remote.scheme != "https" and not loopback_http_allowed:
                raise ValueError("PROPAINTER_REMOTE_URL must use HTTPS")
            if (
                parsed_remote.username is not None
                or parsed_remote.password is not None
                or parsed_remote.path != "/v1/inpaint"
                or parsed_remote.query
                or parsed_remote.fragment
            ):
                raise ValueError(
                    "PROPAINTER_REMOTE_URL must be an exact /v1/inpaint endpoint"
                )

            if self.gpu_tunnel_enabled:
                if not is_loopback_http:
                    raise ValueError(
                        "GPU_TUNNEL_ENABLED requires a loopback HTTP "
                        "PROPAINTER_REMOTE_URL"
                    )
                if self.gpu_tunnel_ssh_host is None:
                    raise ValueError(
                        "GPU_TUNNEL_SSH_HOST is required for the managed GPU tunnel"
                    )
                if self.gpu_tunnel_identity_file is None:
                    raise ValueError(
                        "GPU_TUNNEL_IDENTITY_FILE is required for the managed GPU tunnel"
                    )
                if parsed_remote.port != self.gpu_tunnel_local_port:
                    raise ValueError(
                        "PROPAINTER_REMOTE_URL port must match GPU_TUNNEL_LOCAL_PORT"
                    )

        if self.gpu_tunnel_enabled and self.video_inpainting_backend != "propainter_remote":
            raise ValueError(
                "GPU_TUNNEL_ENABLED requires VIDEO_INPAINTING_BACKEND=propainter_remote"
            )

        if (
            self.gpu_worker_shared_secret is not None
            and len(self.gpu_worker_shared_secret.get_secret_value().encode("utf-8")) < 32
        ):
            raise ValueError("GPU_WORKER_SHARED_SECRET must contain at least 32 bytes")

        if not self.use_mock_telegram and not self.telegram_allowed_user_ids:
            raise ValueError(
                "TELEGRAM_ALLOWED_USER_IDS is required when Telegram approval is live"
            )

        if (
            self.tiktok_publish_enabled
            and not self.tiktok_draft_route_enabled
            and not self.tiktok_post_options_confirmed
        ):
            raise ValueError(
                "TIKTOK_POST_OPTIONS_CONFIRMED=true is required for live Direct Post"
            )
        if (
            self.tiktok_publish_enabled
            and not self.tiktok_client_audited
            and self.tiktok_privacy_level != TikTokPrivacyLevel.SELF_ONLY
        ):
            raise ValueError("unaudited TikTok clients may only publish with SELF_ONLY privacy")

        has_commercial_declaration = (
            self.tiktok_brand_organic_toggle or self.tiktok_brand_content_toggle
        )
        if self.tiktok_commercial_content_disclosure != has_commercial_declaration:
            raise ValueError(
                "TIKTOK_COMMERCIAL_CONTENT_DISCLOSURE must match the selected "
                "brand declaration"
            )
        if (
            self.tiktok_brand_content_toggle
            and self.tiktok_privacy_level != TikTokPrivacyLevel.PUBLIC_TO_EVERYONE
        ):
            raise ValueError(
                "TikTok branded content requires PUBLIC_TO_EVERYONE privacy"
            )

        if not self.use_mock_publisher and not self.publisher_allow_test_endpoints:
            official_api_hosts = {
                "youtube_upload_base_url": "www.googleapis.com",
                "youtube_api_base_url": "www.googleapis.com",
                "youtube_analytics_base_url": "youtubeanalytics.googleapis.com",
                "tiktok_api_base_url": "open.tiktokapis.com",
            }
            for field_name, official_host in official_api_hosts.items():
                endpoint = getattr(self, field_name)
                if endpoint.scheme != "https" or endpoint.host != official_host:
                    raise ValueError(
                        f"{field_name.upper()} must use the official HTTPS API host"
                    )
            if self.youtube_upload_host_suffixes != frozenset({"googleapis.com"}):
                raise ValueError(
                    "YOUTUBE_UPLOAD_HOST_SUFFIXES is pinned in live publishing mode"
                )
            if self.tiktok_upload_host_suffixes != frozenset({"tiktokapis.com"}):
                raise ValueError(
                    "TIKTOK_UPLOAD_HOST_SUFFIXES is pinned in live publishing mode"
                )

        if not self.use_mock_publisher and not self.allow_public_posts:
            if self.youtube_privacy_status == "public":
                raise ValueError(
                    "YOUTUBE_PRIVACY_STATUS=public requires ALLOW_PUBLIC_POSTS=true"
                )
            if self.tiktok_privacy_level != TikTokPrivacyLevel.SELF_ONLY:
                raise ValueError(
                    "a non-SELF_ONLY TIKTOK_PRIVACY_LEVEL requires ALLOW_PUBLIC_POSTS=true"
                )
        if (
            not self.publisher_require_private_first_post
            and not self.allow_public_posts
        ):
            raise ValueError(
                "PUBLISHER_REQUIRE_PRIVATE_FIRST_POST=false requires "
                "ALLOW_PUBLIC_POSTS=true"
            )

        if self.youtube_chunk_size_bytes % (256 * 1024) != 0:
            raise ValueError("YOUTUBE_CHUNK_SIZE_BYTES must be a multiple of 256 KiB")

        route_view_floors = (
            self.min_source_view_count,
            self.tiktok_to_youtube_min_source_view_count,
            self.youtube_to_tiktok_min_source_view_count,
        )
        if self.preferred_source_view_count < max(
            floor for floor in route_view_floors if floor is not None
        ):
            raise ValueError(
                "PREFERRED_SOURCE_VIEW_COUNT must be greater than or equal to every "
                "configured source view floor"
            )

        if self.max_source_duration_seconds <= self.min_source_duration_seconds:
            raise ValueError(
                "MAX_SOURCE_DURATION_SECONDS must be greater than "
                "MIN_SOURCE_DURATION_SECONDS"
            )
        if (
            self.source_short_edit_rescue_enabled
            and self.min_source_duration_seconds
            > self.source_short_edit_rescue_min_seconds
        ):
            raise ValueError(
                "MIN_SOURCE_DURATION_SECONDS cannot exceed "
                "SOURCE_SHORT_EDIT_RESCUE_MIN_SECONDS when short-edit rescue "
                "is enabled"
            )
        if (
            self.source_segment_max_duration_seconds
            <= self.max_source_duration_seconds
        ):
            raise ValueError(
                "SOURCE_SEGMENT_MAX_DURATION_SECONDS must be greater than "
                "MAX_SOURCE_DURATION_SECONDS"
            )
        if (
            self.source_segment_scan_stride_seconds
            > self.source_segment_target_duration_seconds
        ):
            raise ValueError(
                "SOURCE_SEGMENT_SCAN_STRIDE_SECONDS cannot exceed "
                "SOURCE_SEGMENT_TARGET_DURATION_SECONDS"
            )
        # The field's own bounds are wider than the highlight miner accepts, and
        # the miner only complains once it is handed a real candidate - as a
        # ValueError swallowed into "local analysis failed". A value of 22 was
        # therefore accepted at startup and then rejected every single candidate
        # of every run, reported to the operator as "no suitable video". Refuse
        # it here, where the message can name the setting.
        minimum_segment_target = (
            self.source_short_edit_rescue_min_seconds
            if self.source_short_edit_rescue_enabled
            else PREFERRED_TARGET_RENDER_SECONDS
        )
        if self.source_segment_mining_enabled and not (
            minimum_segment_target
            <= self.source_segment_target_duration_seconds
            <= MAX_TARGET_RENDER_SECONDS
        ):
            raise ValueError(
                "SOURCE_SEGMENT_TARGET_DURATION_SECONDS must be between "
                f"{minimum_segment_target} and {MAX_TARGET_RENDER_SECONDS} "
                "when SOURCE_SEGMENT_MINING_ENABLED=true, because the highlight "
                "miner rejects anything outside that range on every candidate"
            )
        if self.source_segment_mining_enabled and not self.source_analysis_enabled:
            raise ValueError(
                "SOURCE_SEGMENT_MINING_ENABLED=true requires "
                "SOURCE_ANALYSIS_ENABLED=true"
            )
        if self.source_preview_enabled and not self.source_segment_mining_enabled:
            raise ValueError(
                "SOURCE_PREVIEW_ENABLED=true requires "
                "SOURCE_SEGMENT_MINING_ENABLED=true"
            )
        if (
            self.source_preview_enabled
            and self.source_preview_max_bytes > self.publisher_max_video_bytes
        ):
            raise ValueError(
                "SOURCE_PREVIEW_MAX_BYTES cannot exceed "
                "PUBLISHER_MAX_VIDEO_BYTES"
            )
        if (
            self.source_preview_enabled
            and self.source_vision_enabled
            and self.source_vision_candidate_limit < 2
        ):
            raise ValueError(
                "SOURCE_PREVIEW_ENABLED=true with local vision requires a "
                "SOURCE_VISION_CANDIDATE_LIMIT of at least 2"
            )
        if (
            self.source_preview_cache_dir.expanduser().resolve()
            == self.source_cache_dir.expanduser().resolve()
        ):
            raise ValueError(
                "SOURCE_PREVIEW_CACHE_DIR must differ from SOURCE_CACHE_DIR"
            )
        if self.source_segment_candidate_limit > self.source_analysis_candidate_limit:
            raise ValueError(
                "SOURCE_SEGMENT_CANDIDATE_LIMIT cannot exceed "
                "SOURCE_ANALYSIS_CANDIDATE_LIMIT"
            )
        if (
            self.source_segment_mining_enabled
            and self.source_vision_enabled
            and self.source_vision_frame_count
            < self.source_segment_visual_candidate_count * 4
        ):
            raise ValueError(
                "SOURCE_VISION_FRAME_COUNT must provide at least four frames per "
                "SOURCE_SEGMENT_VISUAL_CANDIDATE"
            )

        if self.source_vision_admit_edit_formats and not self.source_vision_enabled:
            # The edit-format rule is a vision judgment; without vision there is
            # nothing to tell a tribute from a slideshow.
            raise ValueError(
                "SOURCE_VISION_ADMIT_EDIT_FORMATS requires SOURCE_VISION_ENABLED"
            )

        if self.source_vision_required and not self.source_vision_enabled:
            raise ValueError(
                "SOURCE_VISION_REQUIRED=true requires SOURCE_VISION_ENABLED=true"
            )
        if self.source_vision_enabled and not self.source_analysis_enabled:
            raise ValueError(
                "SOURCE_VISION_ENABLED=true requires SOURCE_ANALYSIS_ENABLED=true; "
                "vision runs only inside local media analysis"
            )
        if self.source_analysis_accepted_limit > self.source_analysis_candidate_limit:
            raise ValueError(
                "SOURCE_ANALYSIS_ACCEPTED_LIMIT cannot exceed SOURCE_ANALYSIS_CANDIDATE_LIMIT"
            )
        if self.source_vision_candidate_limit > self.source_analysis_candidate_limit:
            raise ValueError(
                "SOURCE_VISION_CANDIDATE_LIMIT cannot exceed "
                "SOURCE_ANALYSIS_CANDIDATE_LIMIT"
            )
        if (
            self.source_vision_salvage_max_scene_change_count
            < self.source_max_scene_change_count
        ):
            raise ValueError(
                "SOURCE_VISION_SALVAGE_MAX_SCENE_CHANGE_COUNT cannot be below "
                "SOURCE_MAX_SCENE_CHANGE_COUNT"
            )
        if (
            self.source_vision_high_edit_min_action_score
            < self.source_vision_min_action_score
        ):
            raise ValueError(
                "SOURCE_VISION_HIGH_EDIT_MIN_ACTION_SCORE cannot be below "
                "SOURCE_VISION_MIN_ACTION_SCORE"
            )
        if (
            self.source_vision_high_edit_min_viral_score
            < self.source_vision_min_viral_moment_score
        ):
            raise ValueError(
                "SOURCE_VISION_HIGH_EDIT_MIN_VIRAL_SCORE cannot be below "
                "SOURCE_VISION_MIN_VIRAL_MOMENT_SCORE"
            )

        return self

    def scheduler_timezone_at(self, instant: datetime) -> str:
        """Return the configured IANA timezone active at one aware instant."""

        if instant.tzinfo is None:
            raise ValueError("scheduler timezone lookup requires an aware instant")
        transition_at = self.scheduler_timezone_transition_at
        after_transition = self.scheduler_timezone_after_transition
        if (
            transition_at is not None
            and after_transition is not None
            and instant.astimezone(timezone.utc)
            >= transition_at.astimezone(timezone.utc)
        ):
            return after_transition
        return self.scheduler_timezone

    def scheduler_posting_window_at(
        self,
        instant: datetime,
    ) -> tuple[datetime_time, datetime_time]:
        """Return the audience window for the instant's configured local day."""

        timezone_name = self.scheduler_timezone_at(instant)
        local_day = instant.astimezone(ZoneInfo(timezone_name)).weekday()
        weekday = SCHEDULER_WEEKDAYS[local_day]
        return self.scheduler_posting_windows_by_weekday.get(
            weekday,
            (
                self.scheduler_posting_window_start,
                self.scheduler_posting_window_end,
            ),
        )

    def scheduler_posting_windows(self) -> dict[
        int,
        tuple[datetime_time, datetime_time],
    ]:
        """Return validated weekday overrides in datetime.weekday() order."""

        return {
            SCHEDULER_WEEKDAYS.index(weekday): window
            for weekday, window in self.scheduler_posting_windows_by_weekday.items()
        }


def secret_value(secret: SecretStr | str | None) -> str | None:
    """Return a credential's plaintext, or None when it is absent or blank.

    Call this at the exact point of use. It exists because ``bool(SecretStr(""))``
    is True, so a plain truthiness test on a secret field reports a missing
    credential as present.
    """

    if secret is None:
        return None
    plaintext = secret.get_secret_value() if isinstance(secret, SecretStr) else secret
    if not plaintext.strip():
        return None
    return plaintext


def unknown_env_file_keys(env_file: Path) -> tuple[str, ...]:
    """Return settings-shaped keys of one env file that match no Settings field.

    Only key names are read; values never leave the file.
    """

    if not env_file.is_file():
        return ()
    known_keys = {name.upper() for name in Settings.model_fields}
    unknown_keys: list[str] = []
    for line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip().removeprefix("export ").strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.split("=", 1)[0].strip()
        if not _SETTINGS_SHAPED_ENV_KEY.fullmatch(key):
            continue
        if key in known_keys or key in _DOCUMENTED_PASSTHROUGH_ENV_KEYS:
            continue
        if key not in unknown_keys:
            unknown_keys.append(key)
    return tuple(unknown_keys)


@lru_cache
def get_settings() -> Settings:
    """Return cached runtime settings."""

    settings = Settings()
    configured_env_file = settings.model_config.get("env_file")
    if isinstance(configured_env_file, str):
        ignored_keys = unknown_env_file_keys(Path(configured_env_file))
        if ignored_keys:
            logger.warning(
                "ignoring %d unrecognized %s key(s) that match no setting: %s",
                len(ignored_keys),
                configured_env_file,
                ", ".join(ignored_keys),
            )
    return settings
