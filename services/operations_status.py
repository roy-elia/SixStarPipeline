"""Allowlisted, secret-free projection for local operations visibility."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from config import Settings, get_settings
from manage_launch_agent import LAUNCHCTL_BIN, inspect_status
from models import Platform
from services.api_spend import ApiSpendBlocked, read_status as read_api_spend_status
from services.audit import AuditService
from services.candidate_queue import CandidateQueue
from services.content_portfolio import build_portfolio_plan
from services.creative_experiments import CreativeExperimentStore
from services.discovery_funnel import DiscoveryFunnelLedger
from services.optimizer_policy import optimizer_metadata_policy_fingerprint
from services.original_analysis_workflow import canary_program_status
from services.publish_ledger import PublishLedger
from services.render_telemetry import RenderTelemetryStore
from services.rights_outreach import RightsOutreachLedger
from services.release_policy import assess_render_change_policy
from services.source_registry import SourceRegistry
from services.source_supply import (
    build_source_supply_forecast,
    latest_discovery_failure_reasons,
)
from services.telegram_review_registry import TelegramReviewRegistry
from services.uptime_heartbeat import SupervisorHeartbeat, route_exit_is_ready
from services.watermark_canary import load_watermark_canary_result
from services.watermark_policy import watermark_repair_policy_fingerprint
from services.watermark_quarantine import WatermarkQuarantineStore
from services.youtube_oauth_health import YouTubeOAuthHealthStore
from services.youtube_performance import YouTubePerformanceStore


SCHEMA_VERSION = 19
DEFAULT_LAUNCH_AGENT_LABEL = "com.alcarazattack.pipeline.tiktok-to-youtube"
#: The unit deploy/oracle-free/install-service.sh installs on the Linux VM.
DEFAULT_SYSTEMD_UNIT = "alcaraz-attack-pipeline.service"
SYSTEMCTL_BIN = Path("/usr/bin/systemctl")
_SYSTEMD_UNIT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9@._-]{0,200}\.service$")
#: Renders are contended on a single machine, so an occasional loss is normal
#: and an alert that fires on one is noise. These are set to catch the observed
#: failure mode - a sustained 30% - rather than a bad afternoon.
RENDER_FAILURE_ALERT_SHARE = 0.2
RENDER_FAILURE_ALERT_MINIMUM = 2
RENDER_OUTCOME_WINDOW_DAYS = 7
METADATA_OUTCOME_WINDOW_DAYS = 7
ROUTE_FAILURE_ALERT_STREAK = 2
BACKUP_FRESHNESS_DAYS = 7
TELEGRAM_FAILURE_ALERT_STREAK = 10
TELEGRAM_POLL_WARNING_HOURS = 12
TELEGRAM_POLL_CRITICAL_HOURS = 20
METADATA_FALLBACK_ALERT_MINIMUM = 3
METADATA_FALLBACK_ALERT_SHARE = 0.5


def operator_blockers(
    settings: Settings,
    *,
    tiktok_inbox_waiting: int = 0,
) -> list[dict[str, str]]:
    """Return external account-state blockers that code cannot clear itself."""

    blockers: list[dict[str, str]] = []
    if (
        not settings.use_mock_publisher
        and settings.youtube_privacy_status == "public"
        and settings.allow_public_posts
        and settings.environment != "production"
    ):
        blockers.append(
            {
                "code": "public_posts_require_production_environment",
                "platform": "youtube",
                "summary": (
                    "Public YouTube publishing is blocked while ENVIRONMENT is "
                    f"{settings.environment}."
                ),
                "action": (
                    "Set ENVIRONMENT=production, run preflight, then restart both "
                    "pipeline LaunchAgents."
                ),
            }
        )
    if (
        not settings.use_mock_publisher
        and not settings.youtube_oauth_consent_in_production
    ):
        blockers.append(
            {
                "code": "youtube_oauth_consent_not_in_production",
                "platform": "youtube",
                "summary": "Google OAuth consent-screen Production status is not attested.",
                "action": (
                    "Publish the OAuth consent screen in Google Cloud Console, "
                    "reauthorize once with authorize_youtube.py, then set "
                    "YOUTUBE_OAUTH_CONSENT_IN_PRODUCTION=true."
                ),
            }
        )
    elif (
        not settings.use_mock_publisher
        and not settings.youtube_oauth_scope_verification_complete
        and not settings.youtube_oauth_personal_use_only
    ):
        blockers.append(
            {
                "code": "youtube_oauth_scope_verification_required",
                "platform": "youtube",
                "summary": (
                    "Google OAuth scope verification is incomplete; new "
                    "authorizations still show an unverified-app warning."
                ),
                "action": (
                    "Submit the exact scopes and evidence in "
                    "docs/google-oauth-verification.md, then set "
                    "YOUTUBE_OAUTH_SCOPE_VERIFICATION_COMPLETE=true only after approval."
                ),
            }
        )
    if (
        not settings.use_mock_publisher
        and settings.youtube_performance_enabled
        and not settings.youtube_derived_metrics_compliance_accepted
    ):
        blockers.append(
            {
                "code": "youtube_derived_metrics_compliance_required",
                "platform": "youtube",
                "summary": (
                    "Derived YouTube performance metrics are suppressed pending "
                    "Google's Additional Policy acceptance."
                ),
                "action": (
                    "Submit the Analytics and Reporting compliance audit evidence; "
                    "set YOUTUBE_DERIVED_METRICS_COMPLIANCE_ACCEPTED=true only "
                    "after written acceptance."
                ),
            }
        )
    if settings.tiktok_publish_enabled and settings.tiktok_draft_route_enabled:
        if tiktok_inbox_waiting > 0:
            blockers.append(
                {
                    "code": "tiktok_inbox_completion_required",
                    "platform": "tiktok",
                    "summary": (
                        "TikTok uploads stop in the creator Inbox for manual completion."
                    ),
                    "action": (
                        "Open TikTok's Inbox notifications, continue the editing flow, "
                        "verify the caption and visibility, and publish each approved "
                        "upload."
                    ),
                }
            )
    elif settings.tiktok_publish_enabled:
        blockers.append(
            {
                "code": "tiktok_direct_post_product_ineligible",
                "platform": "tiktok",
                "summary": (
                    "TikTok Direct Post is not eligible for this cross-platform "
                    "repurposing product."
                ),
                "action": (
                    "Use the verified Inbox handoff, or build a separate "
                    "creator-facing product for creator-supplied eligible content "
                    "before requesting a Content Posting API audit."
                ),
            }
        )
    return blockers


class OperationsStatusService:
    """Aggregate only operational counters and fixed-state labels."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        runs_dir: Path | None = None,
        launch_agent_label: str = DEFAULT_LAUNCH_AGENT_LABEL,
        systemd_unit: str = DEFAULT_SYSTEMD_UNIT,
    ) -> None:
        self.settings = settings or get_settings()
        self.runs_dir = (runs_dir or self.settings.audit_runs_dir).expanduser().resolve()
        self.launch_agent_label = launch_agent_label
        self.systemd_unit = systemd_unit

    def snapshot(self, *, now: datetime | None = None) -> dict[str, Any]:
        instant = self._utc(now)
        posting_timezone = self.settings.scheduler_timezone_at(instant)
        local_now = instant.astimezone(ZoneInfo(posting_timezone))
        posting_start, posting_end = self.settings.scheduler_posting_window_at(
            instant
        )
        agent_raw = self._supervisor_status()
        queue = CandidateQueue(self.settings, runs_dir=self.runs_dir)
        source_registry = SourceRegistry(self.settings, runs_dir=self.runs_dir)
        source_health = source_registry.list_health(
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
        )
        source_prospects = source_registry.list_prospects(
            source_platform=Platform.TIKTOK,
            destination_platform=Platform.YOUTUBE_SHORTS,
        )
        enabled_source_health = [item for item in source_health if item.enabled]
        source_counts: dict[str, int] = {}
        for item in enabled_source_health:
            source_counts[item.health_state] = (
                source_counts.get(item.health_state, 0) + 1
            )
        oauth_store = YouTubeOAuthHealthStore(
            self.settings,
            runs_dir=self.runs_dir,
        )
        oauth = oauth_store.current(
            now=instant,
            token_revision=oauth_store.token_revision(self.settings),
        )
        queue_depth = queue.queued_count(Platform.YOUTUBE_SHORTS)
        discovery_failure_reasons = self._latest_discovery_failure_reasons()
        watermark_canary, render_epoch, repair_policy_fingerprint = (
            self._watermark_canary_status()
        )
        watermark_cleanup = WatermarkQuarantineStore(
            self.settings,
            runs_dir=self.runs_dir,
        ).summary(
            policy_fingerprint=repair_policy_fingerprint,
            now=instant,
        )
        render_outcomes = self._render_outcomes(
            now=instant,
            active_since=render_epoch,
            repair_policy_fingerprint=repair_policy_fingerprint,
        )
        metadata_outcomes = self._metadata_outcomes(now=instant)
        subscribe_cue = YouTubePerformanceStore(
            self.settings
        ).subscribe_cue_measurement().as_dict()
        publish_ledger = PublishLedger(self.settings, runs_dir=self.runs_dir)
        tiktok_handoffs = publish_ledger.tiktok_handoff_summary()
        tiktok_handoff_sla = publish_ledger.tiktok_handoff_sla_summary(now=instant)
        blockers = operator_blockers(
            self.settings,
            tiktok_inbox_waiting=int(tiktok_handoff_sla["waiting"]),
        )
        latest_youtube_publish = publish_ledger.latest_successful_publish_at(
            destination_platform=Platform.YOUTUBE_SHORTS
        )
        render_slo = RenderTelemetryStore(
            self.settings,
            path=self.runs_dir / self.settings.render_telemetry_path.name,
        ).summary(now=instant)
        render_change_policy = assess_render_change_policy(
            render_slo,
            change_class="feature",
        )
        creative_experiment = CreativeExperimentStore(
            self.settings,
            path=self.runs_dir / self.settings.creative_experiment_ledger_path.name,
        ).summary()
        review_registry = TelegramReviewRegistry(
            self.runs_dir / self.settings.telegram_review_registry_path.name
        )
        review_counts = review_registry.status_counts()
        review_attention = review_registry.attention_summary(now=instant)
        telegram_transport = review_registry.transport_health()
        last_telegram_poll = self._parse_utc(
            telegram_transport.get("last_successful_poll_at")
        )
        telegram_poll_age = (
            max(0.0, (instant - last_telegram_poll).total_seconds())
            if last_telegram_poll is not None
            else None
        )
        telegram_transport["last_successful_poll_age_seconds"] = telegram_poll_age
        telegram_transport["retention_horizon_state"] = (
            "critical"
            if telegram_poll_age is not None
            and telegram_poll_age >= TELEGRAM_POLL_CRITICAL_HOURS * 3600
            else "warning"
            if telegram_poll_age is not None
            and telegram_poll_age >= TELEGRAM_POLL_WARNING_HOURS * 3600
            else "ready"
            if telegram_poll_age is not None
            else "unknown"
        )
        heartbeat = SupervisorHeartbeat(
            self.runs_dir,
            interval_seconds=900.0,
        )
        cycle_state = heartbeat.cycle_state()
        cycle_health = cycle_state.as_dict(now=instant)
        backup_status = self._backup_status(now=instant)
        rights_outreach = RightsOutreachLedger(
            self.runs_dir / self.settings.rights_outreach_ledger_path.name
        ).summary(now=instant)
        alerts: list[str] = []
        agent_healthy = bool(agent_raw.get("healthy"))
        oauth_ready = bool(oauth and oauth.ready)
        healthy_sources = source_counts.get("healthy", 0)
        queue_blocked_by: str | None = None
        if not oauth_ready:
            queue_blocked_by = (
                oauth.reason_code if oauth is not None else "oauth_unknown"
            )
        elif queue_depth < self.settings.candidate_queue_target_depth:
            if discovery_failure_reasons:
                queue_blocked_by = f"discovery_{discovery_failure_reasons[0]}"
            elif healthy_sources == 0:
                queue_blocked_by = "no_healthy_sources"
        funnel_7d = self._funnel(days=7)
        funnel_runs = int(funnel_7d.get("runs", 0))
        funnel_barren = int(funnel_7d.get("barren_runs", 0))
        source_supply = build_source_supply_forecast(
            self.settings,
            ready_items=queue_depth,
            healthy_sources=healthy_sources,
            blocker=queue_blocked_by,
            now=instant,
            discovery_total_runs=funnel_runs,
            discovery_successful_runs=max(0, funnel_runs - funnel_barren),
        )
        original_root = self.settings.original_analysis_workspace_root.expanduser()
        if (
            not original_root.is_absolute()
            and original_root.parts
            and original_root.parts[0] == "runs"
        ):
            original_root = self.runs_dir.joinpath(*original_root.parts[1:])
        original_canary = canary_program_status(
            original_root,
            target=self.settings.original_analysis_canary_target,
            now=instant,
        )
        portfolio = build_portfolio_plan(
            source_supply,
            today=local_now.date(),
            original_published_this_week=bool(original_canary["approved_this_week"]),
        )
        if not agent_healthy:
            alerts.append("scheduler_offline")
        if not oauth_ready:
            alerts.append("youtube_oauth_not_ready")
        if healthy_sources == 0:
            alerts.append("no_healthy_sources")
        elif healthy_sources < self.settings.source_supply_healthy_source_target:
            alerts.append("source_pool_below_target")
        if queue_depth < self.settings.candidate_queue_target_depth:
            alerts.append("candidate_queue_below_target")
            alerts.extend(
                f"discovery_{reason}" for reason in discovery_failure_reasons[:3]
            )
        # This graph's TikTok destination always repurposes another platform's
        # source. Account audit state cannot make that Direct Post use case
        # eligible, so the only supported live delivery mode is Inbox handoff.
        tiktok_public_ready = False
        alerts.extend(blocker["code"] for blocker in blockers)
        if (
            render_outcomes["active_failed"] >= RENDER_FAILURE_ALERT_MINIMUM
            and render_outcomes["active_failure_share"]
            >= RENDER_FAILURE_ALERT_SHARE
        ):
            alerts.append("renders_failing")
        if (
            watermark_canary["enabled"]
            and watermark_canary["status"] != "passed"
        ):
            alerts.append("watermark_canary_not_ready")
        if watermark_cleanup["quarantined"]:
            alerts.append("watermark_cleanup_quarantined")
        if tiktok_handoff_sla["over_sla"]:
            alerts.append("tiktok_handoff_sla_missed")
        if render_slo["status"] == "missed":
            alerts.append("render_slo_missed")
        if (
            int(metadata_outcomes["generated"]) >= METADATA_FALLBACK_ALERT_MINIMUM
            and float(metadata_outcomes["fallback_share"])
            >= METADATA_FALLBACK_ALERT_SHARE
        ):
            alerts.append("metadata_fallback_high")
        if int(metadata_outcomes["platform_rule_violations"]) > 0:
            alerts.append("metadata_platform_rules_failed")
        if cycle_state.consecutive_route_failures >= ROUTE_FAILURE_ALERT_STREAK:
            alerts.append("route_repeatedly_failing")
        # Measured from when the next cycle was due, not from when the last
        # one started: backoff waits and long cycles are not staleness.
        cycle_overdue = cycle_health["cycle_overdue_seconds"]
        cycle_recent = bool(
            isinstance(cycle_overdue, (int, float))
            and cycle_overdue <= heartbeat.outage_threshold.total_seconds()
        )
        if agent_healthy and not cycle_recent:
            alerts.append("route_cycle_stale")
        if backup_status["stale"]:
            alerts.append("private_backup_stale")
        if backup_status["key_colocated"]:
            alerts.append("private_backup_key_colocated")
        if rights_outreach["follow_ups_due"]:
            alerts.append("rights_follow_up_due")
        if rights_outreach["expiring_30d"]:
            alerts.append("rights_permission_expiring")
        if rights_outreach["expired"]:
            alerts.append("rights_permission_expired")
        if (
            int(telegram_transport["consecutive_failures"])
            >= TELEGRAM_FAILURE_ALERT_STREAK
        ):
            alerts.append("telegram_transport_unavailable")
        if telegram_transport["retention_horizon_state"] == "warning":
            alerts.append("telegram_poll_retention_warning")
        elif telegram_transport["retention_horizon_state"] == "critical":
            alerts.append("telegram_poll_retention_critical")
        route_ready = bool(
            agent_healthy
            and oauth_ready
            and cycle_recent
            and cycle_state.last_exit_code is not None
            and route_exit_is_ready(cycle_state.last_exit_code)
        )
        overall = (
            "healthy"
            if not alerts
            else "degraded"
            if agent_healthy and oauth_ready
            else "blocked"
        )
        return {
            "schema_version": SCHEMA_VERSION,
            "generated_at": instant.isoformat(),
            "overall_state": overall,
            "safety": {
                "youtube_public_enabled": (
                    self.settings.youtube_privacy_status == "public"
                    and self.settings.allow_public_posts
                ),
                "human_approval_required": True,
                "candidate_queue_enabled": self.settings.candidate_queue_enabled,
                "source_registry_enabled": self.settings.source_registry_enabled,
                "source_short_edit_rescue_enabled": (
                    self.settings.source_short_edit_rescue_enabled
                ),
                "source_short_edit_rescue_min_seconds": (
                    self.settings.source_short_edit_rescue_min_seconds
                ),
                "tiktok_public_ready": tiktok_public_ready,
                "tiktok_delivery_mode": (
                    "inbox"
                    if self.settings.tiktok_publish_enabled
                    and self.settings.tiktok_draft_route_enabled
                    else "direct_blocked"
                    if self.settings.tiktok_publish_enabled
                    else "disabled"
                ),
                "youtube_oauth_consent_in_production": (
                    self.settings.youtube_oauth_consent_in_production
                ),
                "youtube_oauth_scope_verification_complete": (
                    self.settings.youtube_oauth_scope_verification_complete
                ),
                "youtube_oauth_personal_use_only": (
                    self.settings.youtube_oauth_personal_use_only
                ),
                "youtube_derived_metrics_compliance_accepted": (
                    self.settings.youtube_derived_metrics_compliance_accepted
                ),
                "youtube_playlist_filing_enabled": (
                    self.settings.youtube_playlist_filing_enabled
                ),
            },
            "schedule": {
                "timezone": posting_timezone,
                "local_time": local_now.strftime("%H:%M"),
                "timezone_transition_at": (
                    self.settings.scheduler_timezone_transition_at.isoformat()
                    if self.settings.scheduler_timezone_transition_at is not None
                    else None
                ),
                "timezone_after_transition": (
                    self.settings.scheduler_timezone_after_transition
                ),
                "preparation_start": (
                    self.settings.candidate_preparation_window_start.strftime("%H:%M")
                ),
                "publication_start": (
                    posting_start.strftime("%H:%M")
                ),
                "publication_end": (
                    posting_end.strftime("%H:%M")
                ),
                "weekday_windows": {
                    weekday: [start.strftime("%H:%M"), end.strftime("%H:%M")]
                    for weekday, (start, end) in (
                        self.settings.scheduler_posting_windows_by_weekday.items()
                    )
                },
            },
            "agent": {
                "installed": bool(agent_raw.get("installed")),
                "loaded": bool(agent_raw.get("loaded")),
                "healthy": agent_healthy,
                "process_running": agent_healthy,
                "route_ready": route_ready,
                "state": str(agent_raw.get("state") or "unknown"),
                **cycle_health,
            },
            "youtube_oauth": {
                "ready": oauth_ready,
                "reason_code": oauth.reason_code if oauth else "stale_or_missing",
                "checked_at": oauth.checked_at.isoformat() if oauth else None,
                "valid_until": oauth.valid_until.isoformat() if oauth else None,
            },
            "queue": {
                "youtube_ready": queue_depth,
                "target_depth": self.settings.candidate_queue_target_depth,
                "shortfall": max(
                    0,
                    self.settings.candidate_queue_target_depth - queue_depth,
                ),
                "blocked_by": queue_blocked_by,
            },
            "source_health": {
                "total": len(source_health),
                "enabled_total": len(enabled_source_health),
                "disabled": len(source_health) - len(enabled_source_health),
                "counts": source_counts,
            },
            "source_supply": source_supply.as_dict(),
            "original_analysis_canary": original_canary,
            "content_portfolio": portfolio.as_dict(),
            "source_prospects": {
                "total": len(source_prospects),
                "relevant": sum(
                    item.prospect_state == "relevant"
                    for item in source_prospects
                ),
                "irrelevant": sum(
                    item.prospect_state == "irrelevant"
                    for item in source_prospects
                ),
                "unavailable": sum(
                    item.prospect_state == "unavailable"
                    for item in source_prospects
                ),
                "retired_irrelevant": sum(
                    item.consecutive_irrelevant >= 3
                    for item in source_prospects
                ),
                "last_refreshed_at": (
                    max(
                        item.last_checked_at for item in source_prospects
                    ).isoformat()
                    if source_prospects
                    else None
                ),
            },
            "discovery": {
                "latest_failure_reason_codes": discovery_failure_reasons,
                # The latest codes describe one cycle out of roughly a hundred a
                # day. The rollup is what shows which gate is actually binding.
                "funnel_1d": self._funnel(days=1),
                "funnel_7d": funnel_7d,
            },
            # Discovery losses are cheap and expected; a render dying after every
            # gate has passed is the most expensive loss in the pipeline, and it
            # appears in neither the funnel nor the publish ledger.
            "render": render_outcomes,
            "render_slo": render_slo,
            "render_change_policy": render_change_policy,
            "metadata": metadata_outcomes,
            "tiktok_handoffs": {
                "waiting_in_inbox": tiktok_handoffs.get(
                    "SEND_TO_USER_INBOX", 0
                ),
                "publish_complete": tiktok_handoffs.get("PUBLISH_COMPLETE", 0),
                "failed": tiktok_handoffs.get("FAILED", 0),
                "expired": tiktok_handoffs.get("EXPIRED", 0),
                "over_sla": tiktok_handoff_sla["over_sla"],
                "oldest_age_seconds": tiktok_handoff_sla["oldest_age_seconds"],
                "sla_seconds": tiktok_handoff_sla["sla_seconds"],
            },
            "creative_experiment": creative_experiment,
            "action_center": {
                "reviews_pending": review_counts.get("pending", 0),
                "reviews_stale": review_attention["stale_pending"],
                "youtube_queue_ready": queue_depth,
                "tiktok_inbox_waiting": tiktok_handoff_sla["waiting"],
                "tiktok_over_sla": tiktok_handoff_sla["over_sla"],
                "oauth_scope_verification_required": (
                    not self.settings.use_mock_publisher
                    and not self.settings.youtube_oauth_scope_verification_complete
                    and not self.settings.youtube_oauth_personal_use_only
                ),
            },
            "watermark_canary": watermark_canary,
            "watermark_cleanup": watermark_cleanup,
            "subscribe_cue": subscribe_cue,
            "publishing": {
                "last_successful_youtube_publish_at": (
                    latest_youtube_publish.isoformat()
                    if latest_youtube_publish is not None
                    else None
                ),
                "last_successful_youtube_publish_age_seconds": (
                    max(0.0, (instant - latest_youtube_publish).total_seconds())
                    if latest_youtube_publish is not None
                    else None
                ),
            },
            "private_backup": backup_status,
            "rights_outreach": rights_outreach,
            "telegram_transport": telegram_transport,
            "operator_blockers": blockers,
            "recent_runs": self._recent_runs(limit=12),
            "api_spend": self._api_spend(instant),
            "alerts": alerts,
        }

    def _api_spend(self, instant: datetime) -> dict[str, object]:
        """Claude API month-to-date spend from the ledger, read-only."""

        payload: dict[str, object] = {
            "llm_provider": self.settings.llm_provider,
            "source_vision_provider": self.settings.source_vision_provider,
            "in_use": self.settings.uses_anthropic_api(),
            "monthly_budget_usd": format(self.settings.anthropic_monthly_budget_usd, "f"),
        }
        try:
            status = read_api_spend_status(self.settings, clock=lambda: instant)
        except ApiSpendBlocked as exc:
            return {**payload, "state": "unreadable", "error": str(exc)[:200]}
        if status is None:
            return {**payload, "state": "no_ledger", "spent_usd": "0"}
        return {**payload, "state": "ok", **status.as_dict()}

    @staticmethod
    def _parse_utc(value: object) -> datetime | None:
        if not isinstance(value, str) or not value:
            return None
        try:
            instant = datetime.fromisoformat(value)
        except ValueError:
            return None
        if instant.tzinfo is None:
            return None
        return instant.astimezone(timezone.utc)

    def _supervisor_status(self) -> dict[str, Any]:
        """Report the supervisor under whichever service manager runs it.

        On the Linux VM there is no launchd, so the LaunchAgent check always
        read "not loaded" and the dashboard showed scheduler_offline for a
        supervisor systemd was running fine. Without launchctl, ask systemd.
        """

        status = inspect_status(self.launch_agent_label)
        if status.get("loaded") or LAUNCHCTL_BIN.is_file():
            return status
        return inspect_systemd_unit(self.systemd_unit)

    def _backup_status(self, *, now: datetime) -> dict[str, object]:
        """Project backup freshness without exposing archive or key paths."""

        backup_dir = self.runs_dir / "backups"
        try:
            archive_times = []
            for path in backup_dir.glob("*.aapbackup"):
                try:
                    if path.is_file() and not path.is_symlink():
                        archive_times.append((path.stat().st_mtime, path))
                except OSError:
                    continue
        except OSError:
            archive_times = []
        latest_entry = max(archive_times, key=lambda item: item[0], default=None)
        latest = latest_entry[1] if latest_entry is not None else None
        created_at = (
            datetime.fromtimestamp(latest_entry[0], timezone.utc)
            if latest_entry is not None
            else None
        )
        age_seconds = (
            max(0.0, (now - created_at).total_seconds())
            if created_at is not None
            else None
        )
        local_key = self.runs_dir / ".secrets" / "private-backup.key"
        key_colocated = local_key.is_file() and not local_key.is_symlink()
        receipt_path = backup_dir / ".last_verified.json"
        verified_at: datetime | None = None
        verified_archive: str | None = None
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            verified_at = self._event_timestamp(receipt.get("verified_at"))
            value = receipt.get("archive_name")
            verified_archive = value if isinstance(value, str) else None
        except (FileNotFoundError, OSError, ValueError, AttributeError):
            verified_at = None
        verification_current = bool(
            latest is not None
            and verified_at is not None
            and verified_archive == latest.name
            and verified_at >= created_at
        )
        stale = (
            age_seconds is None
            or age_seconds
            > timedelta(days=BACKUP_FRESHNESS_DAYS).total_seconds()
            or not verification_current
        )
        return {
            "archives": len(archive_times),
            "latest_created_at": created_at.isoformat() if created_at else None,
            "latest_age_seconds": age_seconds,
            "last_verified_at": verified_at.isoformat() if verified_at else None,
            "verification_current": verification_current,
            "stale": stale,
            "freshness_days": BACKUP_FRESHNESS_DAYS,
            "key_colocated": key_colocated,
        }

    def _latest_discovery_failure_reasons(self) -> list[str]:
        """Keep the read seam mockable while sharing classification with scheduling."""

        return latest_discovery_failure_reasons(
            self.settings,
            runs_dir=self.runs_dir,
        )

    def _metadata_outcomes(self, *, now: datetime) -> dict[str, object]:
        """Measure how often source-derived fallback metadata actually ships."""

        root = AuditService(self.settings, runs_dir=self.runs_dir).runs_dir
        cutoff = now - timedelta(days=METADATA_OUTCOME_WINDOW_DAYS)
        current_fingerprint = optimizer_metadata_policy_fingerprint()
        generated = fallback = repaired = regenerated = rule_violations = 0
        historical_ignored = 0
        fallback_reasons: dict[str, int] = {}
        try:
            run_dirs = [
                path
                for path in root.iterdir()
                if path.is_dir()
                and not path.is_symlink()
                and path.name != "local"
            ]
        except (FileNotFoundError, OSError):
            run_dirs = []
        for run_dir in run_dirs:
            try:
                lines = (run_dir / "events.jsonl").read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()
            except (FileNotFoundError, OSError):
                continue
            for line in lines:
                if '"event_type":"optimize_completed"' not in line.replace(" ", ""):
                    continue
                try:
                    event = json.loads(line)
                except (json.JSONDecodeError, AttributeError):
                    continue
                if not isinstance(event, dict):
                    continue
                observed_at = self._event_timestamp(event.get("timestamp"))
                if observed_at is None or observed_at < cutoff:
                    continue
                payload = event.get("payload")
                payload = payload if isinstance(payload, dict) else {}
                if payload.get("optimizer_policy_fingerprint") != current_fingerprint:
                    historical_ignored += 1
                    continue
                generated += 1
                repaired += payload.get("schema_repaired") is True
                fallback += payload.get("fallback_used") is True or (
                    payload.get("fallback_used") is None
                    and payload.get("metadata_grounded") is False
                )
                regenerated += int(payload.get("generation_attempts") == 2)
                reason = payload.get("fallback_reason")
                if isinstance(reason, str) and reason:
                    fallback_reasons[reason] = fallback_reasons.get(reason, 0) + 1
                failures = payload.get("platform_rule_failures")
                if isinstance(failures, list) and failures:
                    rule_violations += 1
        return {
            "generated": generated,
            "fallback": fallback,
            "fallback_share": round(fallback / generated, 3) if generated else 0.0,
            "schema_repaired": repaired,
            "regenerated": regenerated,
            "fallback_reasons": fallback_reasons,
            "platform_rule_violations": rule_violations,
            "policy_fingerprint": current_fingerprint,
            "historical_ignored": historical_ignored,
            "window_days": METADATA_OUTCOME_WINDOW_DAYS,
        }

    def _watermark_canary_status(
        self,
    ) -> tuple[dict[str, object], datetime | None, str]:
        """Expose only deployment-relevant fields from the private canary result."""

        enabled = self.settings.source_watermark_canary_enabled
        result = load_watermark_canary_result(self.settings) if enabled else None
        current_fingerprint = watermark_repair_policy_fingerprint(self.settings)
        recorded_fingerprint = str(result.get("policy_fingerprint") or "") if result else ""
        policy_current = bool(
            enabled
            and result
            and result.get("status") == "passed"
            and recorded_fingerprint == current_fingerprint
        )
        reported_status = str(result.get("status")) if result else (
            "missing" if enabled else "disabled"
        )
        if reported_status == "passed" and not policy_current:
            reported_status = "stale"
        checked_at = result.get("checked_at") if result else None
        epoch = self._event_timestamp(checked_at) if policy_current else None
        public = {
            "enabled": enabled,
            "status": reported_status,
            "checked_at": checked_at,
            "elapsed_seconds": result.get("elapsed_seconds") if result else None,
            "source_mark_resolution": (
                result.get("source_mark_resolution") if result else None
            ),
            "policy_current": policy_current,
            "fixture_count": result.get("fixture_count") if result else None,
            "full_path_count": result.get("full_path_count") if result else None,
            "detection_count": result.get("detection_count") if result else None,
            "negative_count": result.get("negative_count") if result else None,
        }
        return public, epoch, current_fingerprint

    def _render_outcomes(
        self,
        *,
        now: datetime,
        active_since: datetime | None,
        repair_policy_fingerprint: str,
    ) -> dict[str, object]:
        """Count recent production renders that produced a file or failed.

        Read from the audit event stream rather than a ledger because a render
        failure never reaches one: the funnel counts discovery and the publish
        ledger counts publishes, so a candidate dying between them was only ever
        visible by reading per-thread event logs by hand.
        """

        root = AuditService(self.settings, runs_dir=self.runs_dir).runs_dir
        cutoff = now - timedelta(days=RENDER_OUTCOME_WINDOW_DAYS)
        done = failed = active_done = active_failed = 0
        failure_categories = {
            "source_access": 0,
            "source_processing": 0,
            "watermark_removal": 0,
            "render": 0,
            "output_validation": 0,
        }
        latest_failure: dict[str, str] | None = None
        latest_failure_at: datetime | None = None
        active_failure_categories = dict.fromkeys(failure_categories, 0)
        active_latest_failure: dict[str, str] | None = None
        active_latest_failure_at: datetime | None = None
        try:
            run_dirs = [
                path
                for path in root.iterdir()
                if path.is_dir()
                and not path.is_symlink()
                and path.name != "local"
            ]
        except (FileNotFoundError, OSError):
            return {
                "attempts": 0,
                "failed": 0,
                "failure_share": 0.0,
                "window_days": RENDER_OUTCOME_WINDOW_DAYS,
                "failure_categories": failure_categories,
                "latest_failure": None,
                "active_since": active_since.isoformat() if active_since else None,
                "active_attempts": 0,
                "active_failed": 0,
                "active_failure_share": 0.0,
                "active_failure_categories": active_failure_categories,
                "active_latest_failure": None,
                "historical_attempts": 0,
            }
        for run_dir in run_dirs:
            try:
                lines = (run_dir / "events.jsonl").read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()
            except (FileNotFoundError, OSError):
                continue
            for line in lines:
                # Substring first: parsing every event of every run to find two
                # types is the dashboard's most expensive read otherwise.
                if "render_" not in line:
                    continue
                try:
                    event = json.loads(line)
                except (json.JSONDecodeError, AttributeError):
                    continue
                if not isinstance(event, dict):
                    continue
                observed_at = self._event_timestamp(event.get("timestamp"))
                if observed_at is None or observed_at < cutoff:
                    continue
                event_type = event.get("event_type")
                payload = event.get("payload")
                payload = payload if isinstance(payload, dict) else {}
                reason = str(payload.get("error_message") or "").strip()
                is_active_policy = active_since is None or (
                    observed_at >= active_since
                    and payload.get("repair_policy_fingerprint")
                    == repair_policy_fingerprint
                )
                # Before render_failed existed, failures were emitted as
                # render_completed with an error payload. Keep the rolling
                # window honest while those legacy rows age out.
                is_failure = event_type == "render_failed" or (
                    event_type == "render_completed" and bool(reason)
                )
                if event_type == "render_completed" and not is_failure:
                    done += 1
                    if is_active_policy:
                        active_done += 1
                elif is_failure:
                    failed += 1
                    is_watermark = bool(payload.get("source_mark_unrepairable")) or (
                        "sourcemarkunrepairable" in reason.casefold()
                        or "watermark" in reason.casefold()
                    )
                    reported_category = str(payload.get("failure_kind") or "")
                    failure_code = str(payload.get("failure_code") or "")
                    category = (
                        reported_category
                        if reported_category in failure_categories
                        else "watermark_removal"
                        if is_watermark
                        else "render"
                    )
                    failure_categories[category] += 1
                    if is_active_policy:
                        active_failed += 1
                        active_failure_categories[category] += 1
                    if latest_failure_at is None or observed_at > latest_failure_at:
                        latest_failure_at = observed_at
                        latest_failure = {
                            "timestamp": observed_at.isoformat(),
                            "category": category,
                            "code": failure_code or "legacy_unclassified",
                            "reason": reason[:500] or "No reason was recorded.",
                        }
                    if is_active_policy and (
                        active_latest_failure_at is None
                        or observed_at > active_latest_failure_at
                    ):
                        active_latest_failure_at = observed_at
                        active_latest_failure = {
                            "timestamp": observed_at.isoformat(),
                            "category": category,
                            "code": failure_code or "legacy_unclassified",
                            "reason": reason[:500] or "No reason was recorded.",
                        }
        attempts = done + failed
        active_attempts = active_done + active_failed
        return {
            "attempts": attempts,
            "failed": failed,
            "failure_share": round(failed / attempts, 3) if attempts else 0.0,
            "window_days": RENDER_OUTCOME_WINDOW_DAYS,
            "failure_categories": failure_categories,
            "latest_failure": latest_failure,
            "active_since": active_since.isoformat() if active_since else None,
            "active_attempts": active_attempts,
            "active_failed": active_failed,
            "active_failure_share": (
                round(active_failed / active_attempts, 3) if active_attempts else 0.0
            ),
            "active_failure_categories": active_failure_categories,
            "active_latest_failure": active_latest_failure,
            "historical_attempts": attempts - active_attempts,
        }

    def _funnel(self, *, days: int) -> dict[str, object]:
        """Roll discovery outcomes up over a window, worst gate first."""

        try:
            summary = DiscoveryFunnelLedger(
                self.settings, runs_dir=self.runs_dir
            ).summary(days=days)
        except Exception:  # noqa: BLE001 - the dashboard must still render
            return {"available": False}
        return {
            "available": True,
            "runs": summary.total_runs,
            "barren_runs": summary.barren_runs,
            "barren_share": round(summary.barren_share, 3),
            "binding_reason": summary.binding_reason,
            "reasons": [
                {
                    "code": reason.reason_code,
                    "runs": reason.runs,
                    "candidates": reason.candidates,
                }
                for reason in summary.reasons[:8]
            ],
        }

    def _recent_runs(self, *, limit: int) -> list[dict[str, str | None]]:
        root = AuditService(self.settings, runs_dir=self.runs_dir).runs_dir
        try:
            candidates = sorted(
                (
                    path
                    for path in root.iterdir()
                    if path.is_dir()
                    and not path.is_symlink()
                    and path.name != "local"
                ),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )[:limit]
        except FileNotFoundError:
            return []
        summaries: list[dict[str, str | None]] = []
        for run_dir in candidates:
            event_path = run_dir / "events.jsonl"
            try:
                lines = event_path.read_text(encoding="utf-8").splitlines()[-20:]
            except (FileNotFoundError, OSError, UnicodeDecodeError):
                continue
            events: list[dict[str, Any]] = []
            for line in lines:
                try:
                    event = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    continue
                if isinstance(event, dict):
                    events.append(event)
            if not events:
                continue
            latest = events[-1]
            completion = next(
                (
                    event
                    for event in reversed(events)
                    if event.get("event_type") == "pipeline_completed"
                ),
                latest,
            )
            stage = completion.get("stage")
            summaries.append(
                {
                    "timestamp": (
                        str(completion.get("timestamp"))
                        if completion.get("timestamp")
                        else None
                    ),
                    "stage": str(stage) if stage else "unknown",
                    "outcome": (
                        "completed"
                        if stage in {"published", "approved", "queued"}
                        else "failed"
                        if stage == "failed"
                        else "pending"
                    ),
                }
            )
        return summaries

    @staticmethod
    def _utc(value: datetime | None) -> datetime:
        instant = value or datetime.now(timezone.utc)
        if instant.tzinfo is None:
            raise ValueError("operations status clock must be timezone-aware")
        return instant.astimezone(timezone.utc)

    @staticmethod
    def _event_timestamp(value: object) -> datetime | None:
        if not isinstance(value, str):
            return None
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc)


def inspect_systemd_unit(unit: str) -> dict[str, Any]:
    """Return the same health shape as inspect_status, for a systemd unit."""

    if _SYSTEMD_UNIT_PATTERN.fullmatch(unit) is None:
        raise ValueError("systemd unit name is invalid")
    properties: dict[str, str] = {}
    try:
        result = subprocess.run(
            [
                str(SYSTEMCTL_BIN),
                "show",
                unit,
                "--property=LoadState,ActiveState,SubState,MainPID",
            ],
            capture_output=True,
            text=True,
            shell=False,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        result = None
    if result is not None and result.returncode == 0:
        for line in result.stdout.splitlines():
            key, separator, value = line.partition("=")
            if separator:
                properties[key.strip()] = value.strip()
    try:
        pid = int(properties.get("MainPID", "0"))
    except ValueError:
        pid = 0
    installed = properties.get("LoadState") == "loaded"
    active = properties.get("ActiveState") == "active"
    state = properties.get("SubState") or None
    return {
        "label": unit,
        "installed": installed,
        "loaded": installed and active,
        "healthy": bool(installed and active and state == "running" and pid > 0),
        "state": state,
        "pid": pid or None,
    }
