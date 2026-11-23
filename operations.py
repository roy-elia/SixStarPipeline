"""Local-only operations dashboard and isolated queue canary."""

from __future__ import annotations

import argparse
import json
import tempfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlsplit

from config import Settings, get_settings
from models import Platform
from services.candidate_queue import CandidateQueue
from services.operations_status import (
    DEFAULT_LAUNCH_AGENT_LABEL,
    DEFAULT_SYSTEMD_UNIT,
    OperationsStatusService,
)


HTML = b"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Pipeline Operations</title><link rel="stylesheet" href="/styles.css"></head>
<body><header><div><p class="eyebrow">ALCARAZ ATTACK</p><h1>Pipeline operations</h1></div>
<div id="overall" class="state">Loading</div></header>
<main>
<section><h2>Safety and schedule</h2><div id="safety" class="metrics"></div></section>
<section><h2>Publishing readiness</h2><div id="readiness" class="metrics"></div></section>
<section><h2>Operator blockers</h2><ul id="blockers"></ul></section>
<section><h2>Source supply</h2><div id="sources" class="metrics"></div></section>
<section><h2>Claude API spend (UTC month)</h2><div id="api_spend" class="metrics"></div></section>
<section><h2>Recent runs</h2><table><thead><tr><th>Time</th><th>Stage</th><th>Outcome</th></tr></thead>
<tbody id="runs"></tbody></table></section>
<section><h2>Alerts</h2><ul id="alerts"></ul></section>
</main><script src="/app.js"></script></body></html>"""

CSS = b"""*{box-sizing:border-box}body{margin:0;background:#0d1117;color:#e6edf3;font:15px system-ui,sans-serif}
header{display:flex;justify-content:space-between;align-items:end;padding:28px 32px;border-bottom:1px solid #30363d}
h1{font-size:28px;margin:4px 0 0;letter-spacing:0}.eyebrow{margin:0;color:#7d8590;font-size:12px}
.state{padding:8px 12px;border:1px solid #3d444d;border-radius:6px;font-weight:700}
main{max-width:1120px;margin:auto}section{padding:24px 20px;border-bottom:1px solid #21262d}
h2{font-size:15px;margin:0 0 14px;color:#b1bac4}.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:1px;background:#30363d}
.metric{background:#161b22;padding:14px;min-height:72px}.metric b{display:block;font-size:19px;margin-top:8px}
.metric span{color:#8c959f;font-size:12px}table{width:100%;border-collapse:collapse;table-layout:fixed}
th,td{text-align:left;padding:10px;border-bottom:1px solid #21262d;overflow-wrap:anywhere}th{color:#8c959f;font-size:12px}
ul{margin:0;padding-left:20px;color:#f0b45d}.healthy{color:#3fb950}.degraded{color:#d29922}.blocked{color:#f85149}
@media(max-width:600px){header{padding:20px;align-items:start;gap:16px}h1{font-size:23px}
th,td{padding:9px;font-size:12px}th:first-child,td:first-child{width:56%}}"""

JS = b"""const text=(v)=>v===null||v===undefined?'--':String(v);
const ESCAPES={'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'};
const esc=(v)=>text(v).replace(/[&<>"']/g,(c)=>ESCAPES[c]);
const metric=(label,value)=>`<div class="metric"><span>${esc(label)}</span><b>${esc(value)}</b></div>`;
async function refresh(){const r=await fetch('/api/v1/status',{cache:'no-store'});const s=await r.json();
const overall=document.getElementById('overall');overall.textContent=s.overall_state;overall.className='state '+s.overall_state;
document.getElementById('safety').innerHTML=metric('YouTube public',s.safety.youtube_public_enabled)+metric('Human approval',s.safety.human_approval_required)+metric('Local time',s.schedule.local_time)+metric('Publish window',s.schedule.publication_start+'-'+s.schedule.publication_end);
document.getElementById('readiness').innerHTML=metric('Process',s.agent.process_running?'running':'offline')+metric('Route',s.agent.route_ready?'ready':'blocked')+metric('Consecutive route failures',s.agent.consecutive_route_failures)+metric('Last productive cycle',s.agent.last_productive_cycle_at)+metric('Last YouTube publish',s.publishing.last_successful_youtube_publish_at)+metric('Telegram polling',s.telegram_transport.reason_code)+metric('Telegram retention horizon',s.telegram_transport.retention_horizon_state)+metric('Telegram failures',s.telegram_transport.consecutive_failures)+metric('YouTube OAuth token',s.youtube_oauth.ready?'ready':s.youtube_oauth.reason_code)+metric('Google consent',s.safety.youtube_oauth_consent_in_production?'production':'action required')+metric('Google scopes',s.safety.youtube_oauth_scope_verification_complete?'verified':s.safety.youtube_oauth_personal_use_only?'not required (personal)':'action required')+metric('Derived-metric compliance',s.safety.youtube_derived_metrics_compliance_accepted?'accepted':'blocked')+metric('Playlist filing',s.safety.youtube_playlist_filing_enabled?'enabled':'least privilege')+metric('Short-source rescue',s.safety.source_short_edit_rescue_enabled?'enabled ('+s.safety.source_short_edit_rescue_min_seconds+'s)':'disabled')+metric('Approved queue',s.queue.youtube_ready+'/'+s.queue.target_depth)+metric('Queue blocker',s.queue.blocked_by||'none')+metric('Reviews pending',s.action_center.reviews_pending)+metric('Stale reviews',s.action_center.reviews_stale)+metric('TikTok delivery',s.safety.tiktok_delivery_mode)+metric('TikTok Inbox waiting',s.tiktok_handoffs.waiting_in_inbox)+metric('TikTok over SLA',s.tiktok_handoffs.over_sla)+metric('TikTok completed',s.tiktok_handoffs.publish_complete)+metric('TikTok expired',s.tiktok_handoffs.expired)+metric('Metadata fallback',Math.round(s.metadata.fallback_share*100)+'%')+metric('Subscribe-cue samples left',s.subscribe_cue.remaining_posts)+metric('Render SLO',s.render_slo.status+' ('+s.render_slo.attempts+'/'+s.render_slo.minimum_attempts+')')+metric('Feature release policy',s.render_change_policy.allowed?'open':'frozen')+metric('Render p95',s.render_slo.p95_seconds===null?'collecting':Math.round(s.render_slo.p95_seconds)+'s')+metric('Slowest render phase',s.render_slo.slowest_phase||'collecting')+metric('Creative experiment',s.creative_experiment.status)+metric('Backup age',s.private_backup.latest_age_seconds===null?'missing':Math.round(s.private_backup.latest_age_seconds/86400)+'d')+metric('Backup key',s.private_backup.key_colocated?'co-located':'separate/not local')+metric('Watermark quarantined',s.watermark_cleanup.quarantined)+metric('Machine repair pass',s.watermark_cleanup.successes+'/'+s.watermark_cleanup.attempts)+metric('Current render failures',s.render.active_failed+'/'+s.render.active_attempts)+metric('Latest current issue',s.render.active_latest_failure?s.render.active_latest_failure.category:'none');
document.getElementById('blockers').innerHTML=(s.operator_blockers.length?s.operator_blockers:[{summary:'none',action:''}]).map(x=>`<li><b>${esc(x.summary)}</b>${x.action?' '+esc(x.action):''}</li>`).join('');
const a=s.api_spend||{};document.getElementById('api_spend').innerHTML=metric('Provider',a.llm_provider+' / vision '+a.source_vision_provider)+metric('State',a.state)+metric('Spent',a.spent_usd===undefined?'--':'$'+a.spent_usd)+metric('Reserved',a.reserved_usd===undefined?'--':'$'+a.reserved_usd)+metric('Remaining',a.remaining_usd===undefined?'--':'$'+a.remaining_usd)+metric('Projected month end',a.projected_month_end_usd===undefined?'--':'$'+a.projected_month_end_usd)+metric('Monthly budget','$'+a.monthly_budget_usd);
const c=s.source_health.counts;document.getElementById('sources').innerHTML=metric('Healthy',c.healthy||0)+metric('Active tracked',s.source_health.enabled_total)+metric('Ready runway',s.source_supply.runway_days===null?'no scheduled posts':s.source_supply.runway_days+'d')+metric('Discovery yield',s.source_supply.historical_yield===null?'unmeasured':Math.round(s.source_supply.historical_yield*100)+'% ('+s.source_supply.runway_confidence+')')+metric('Next content lane',s.content_portfolio.next_lane)+metric('Lane reason',s.content_portfolio.reason)+metric('Supply drought',s.source_supply.drought_active?(s.source_supply.drought_reason||'active'):'none')+metric('Tournament activity',s.source_supply.tournament_activity||'none')+metric('Recommended retry',Math.round(s.source_supply.recommended_retry_seconds/60)+'m')+metric('Rights drafts',s.rights_outreach.counts.drafted)+metric('Rights follow-ups due',s.rights_outreach.follow_ups_due)+metric('Relevant prospects',s.source_prospects.relevant)+metric('Retired prospects',s.source_prospects.retired_irrelevant);
document.getElementById('runs').innerHTML=s.recent_runs.map(x=>`<tr><td>${esc(x.timestamp)}</td><td>${esc(x.stage)}</td><td>${esc(x.outcome)}</td></tr>`).join('');
document.getElementById('alerts').innerHTML=(s.alerts.length?s.alerts:['none']).map(x=>`<li>${esc(x)}</li>`).join('');}
refresh();setInterval(refresh,10000);"""


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Inspect local pipeline operations.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    status = subparsers.add_parser("status")
    status.add_argument("--json", action="store_true")
    status.add_argument("--runs-dir", type=Path, default=Path("runs"))
    # Each route runs under its own LaunchAgent label, so the dashboard has to be
    # told which supervisor it is watching.
    status.add_argument("--launch-agent-label", default=DEFAULT_LAUNCH_AGENT_LABEL)
    status.add_argument("--systemd-unit", default=DEFAULT_SYSTEMD_UNIT)
    serve = subparsers.add_parser("serve")
    serve.add_argument("--bind", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=None)
    serve.add_argument("--runs-dir", type=Path, default=Path("runs"))
    serve.add_argument("--launch-agent-label", default=DEFAULT_LAUNCH_AGENT_LABEL)
    serve.add_argument("--systemd-unit", default=DEFAULT_SYSTEMD_UNIT)
    canary = subparsers.add_parser("canary")
    canary.add_argument("target", choices=("queue",))
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    settings = get_settings()
    if args.command == "canary":
        result = run_queue_canary(settings)
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["passed"] else 1
    service = OperationsStatusService(
        settings,
        runs_dir=args.runs_dir.expanduser().resolve(),
        launch_agent_label=args.launch_agent_label,
        systemd_unit=args.systemd_unit,
    )
    if args.command == "status":
        snapshot = service.snapshot()
        if args.json:
            print(json.dumps(snapshot, indent=2, sort_keys=True))
        else:
            print(_text_status(snapshot))
        return 0 if snapshot["overall_state"] == "healthy" else 1
    if args.bind != "127.0.0.1":
        raise ValueError("operations dashboard must bind to 127.0.0.1")
    port = args.port or settings.operations_dashboard_port
    server = ThreadingHTTPServer(
        (args.bind, port),
        _handler(service, port=port),
    )
    print(json.dumps({"operations_dashboard": "ready", "port": port}))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 130
    finally:
        server.server_close()
    return 0


def run_queue_canary(settings: Settings) -> dict[str, Any]:
    """Exercise queue semantics in an isolated directory with no workers/providers."""

    production_path = CandidateQueue.storage_path(settings)
    checks: list[str] = []
    now = datetime.now(timezone.utc)
    canary_parent = settings.audit_runs_dir.expanduser().resolve().parent
    canary_parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(
        prefix="pipeline-queue-canary-",
        dir=canary_parent,
    ) as directory:
        root = Path(directory)
        runs_dir = root / "runs"
        runs_dir.mkdir(mode=0o700)
        checkpoint = root / "checkpoint.sqlite"
        canary_settings = Settings(
            mock_mode=True,
            candidate_queue_path=runs_dir / "candidate_queue.sqlite",
            _env_file=None,
        )
        queue = CandidateQueue(canary_settings, runs_dir=runs_dir)
        if (
            queue.path == production_path
            or not queue.path.is_relative_to(root.resolve())
        ):
            raise RuntimeError("queue canary storage is not structurally isolated")
        for index, source in enumerate(("one", "two"), start=1):
            queue.enqueue(
                thread_id=f"canary-thread-{index}",
                source_platform=Platform.TIKTOK,
                source_key=f"tiktok:canary-{source}",
                destination_platform=Platform.YOUTUBE_SHORTS,
                render_id=f"canary-render-{index}",
                content_sha256=str(index) * 64,
                approval_sha256=str(index + 2) * 64,
                checkpoint_db=checkpoint,
                runs_dir=runs_dir,
                review_message_id=None,
                now=now + timedelta(seconds=index),
            )
        if queue.queued_count(Platform.YOUTUBE_SHORTS) != 2:
            raise RuntimeError("queue canary depth check failed")
        checks.append("depth")
        first = queue.claim_next(Platform.YOUTUBE_SHORTS, now=now + timedelta(minutes=1))
        if first is None or first.thread_id != "canary-thread-1":
            raise RuntimeError("queue canary FIFO check failed")
        queue.mark_published(first.candidate_id, now=now + timedelta(minutes=2))
        checks.append("fifo")
        second = queue.claim_next(Platform.YOUTUBE_SHORTS, now=now + timedelta(minutes=3))
        if second is None or second.thread_id != "canary-thread-2":
            raise RuntimeError("queue canary terminal transition failed")
        queue.mark_failed(second.candidate_id, "canary", now=now + timedelta(minutes=4))
        checks.append("terminal_states")
    checks.append("production_isolation")
    return {"passed": True, "checks": checks}


def _handler(
    service: OperationsStatusService,
    *,
    port: int,
) -> type[BaseHTTPRequestHandler]:
    allowed_hosts = {"127.0.0.1", "localhost"}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
            host = self.headers.get("Host", "")
            hostname = urlsplit(f"http://{host}").hostname
            if hostname not in allowed_hosts:
                self._send(400, b"invalid host", "text/plain; charset=utf-8")
                return
            path = urlsplit(self.path).path
            if path == "/":
                self._send(200, HTML, "text/html; charset=utf-8")
            elif path == "/styles.css":
                self._send(200, CSS, "text/css; charset=utf-8")
            elif path == "/app.js":
                self._send(200, JS, "text/javascript; charset=utf-8")
            elif path == "/healthz":
                self._send(200, b'{"status":"ok"}', "application/json")
            elif path == "/readyz":
                try:
                    service.snapshot()
                except Exception:
                    self._send(503, b'{"ready":false}', "application/json")
                else:
                    self._send(200, b'{"ready":true}', "application/json")
            elif path == "/api/v1/status":
                payload = json.dumps(
                    service.snapshot(),
                    separators=(",", ":"),
                ).encode("utf-8")
                self._send(200, payload, "application/json")
            else:
                self._send(404, b"not found", "text/plain; charset=utf-8")

        def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
            self._send(405, b"method not allowed", "text/plain; charset=utf-8")

        def log_message(self, _format: str, *_args: object) -> None:
            return

        def _send(self, status: int, payload: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
            )
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(payload)

    return Handler


def _api_spend_line(spend: dict[str, Any]) -> str:
    if spend.get("state") != "ok":
        return (
            f"Claude API spend: {spend.get('state', 'unknown')} "
            f"(budget ${spend.get('monthly_budget_usd', '?')})"
        )
    return (
        f"Claude API spend {spend['month']}: ${spend['spent_usd']} spent, "
        f"${spend['reserved_usd']} reserved, ${spend['remaining_usd']} remaining "
        f"of ${spend['monthly_budget_usd']}; projected ${spend['projected_month_end_usd']}"
    )


def _text_status(snapshot: dict[str, Any]) -> str:
    return "\n".join(
        (
            f"Overall: {snapshot['overall_state']}",
            f"Supervisor: {snapshot['agent']['state']}",
            "Route readiness: "
            + ("ready" if snapshot["agent"]["route_ready"] else "blocked")
            + f"; consecutive failures "
            f"{snapshot['agent']['consecutive_route_failures']}",
            "Last productive cycle: "
            f"{snapshot['agent']['last_productive_cycle_at'] or 'not recorded'}",
            "Last YouTube publish: "
            f"{snapshot['publishing']['last_successful_youtube_publish_at'] or 'none'}",
            f"YouTube OAuth: {snapshot['youtube_oauth']['reason_code']}",
            "Google OAuth consent: "
            + (
                "production"
                if snapshot["safety"]["youtube_oauth_consent_in_production"]
                else "action required"
            ),
            "Queue: "
            f"{snapshot['queue']['youtube_ready']}/"
            f"{snapshot['queue']['target_depth']}; blocker "
            f"{snapshot['queue']['blocked_by'] or 'none'}",
            f"Healthy sources: {snapshot['source_health']['counts'].get('healthy', 0)}",
            "Source runway: "
            + (
                "goal disabled"
                if snapshot["source_supply"]["runway_days"] is None
                else f"{snapshot['source_supply']['runway_days']} day(s)"
            )
            + f"; drought {snapshot['source_supply']['drought_reason'] or 'none'}"
            + f"; retry {snapshot['source_supply']['recommended_retry_seconds'] // 60}m",
            "Render failures "
            f"({snapshot['render']['window_days']}d): "
            f"{snapshot['render']['failed']}/{snapshot['render']['attempts']}",
            "Render SLO: "
            f"{snapshot['render_slo']['status']} at "
            f"{snapshot['render_slo']['attempts']}/"
            f"{snapshot['render_slo']['minimum_attempts']} outcomes; "
            f"{snapshot['render_slo']['successes']} successful; p95 "
            f"{snapshot['render_slo']['p95_seconds'] or 'collecting'}s",
            "Slowest render phase: "
            f"{snapshot['render_slo']['slowest_phase'] or 'collecting'}",
            "Feature release policy: "
            + (
                "open"
                if snapshot["render_change_policy"]["allowed"]
                else "frozen"
            ),
            _api_spend_line(snapshot.get("api_spend") or {}),
            "Metadata fallback "
            f"({snapshot['metadata']['window_days']}d): "
            f"{snapshot['metadata']['fallback']}/{snapshot['metadata']['generated']}",
            "TikTok Inbox waiting/completed/expired: "
            f"{snapshot['tiktok_handoffs']['waiting_in_inbox']}/"
            f"{snapshot['tiktok_handoffs']['publish_complete']}/"
            f"{snapshot['tiktok_handoffs']['expired']}",
            "Pending actions: "
            f"{snapshot['action_center']['reviews_pending']} review(s), "
            f"{snapshot['action_center']['reviews_stale']} stale review(s), "
            f"{snapshot['action_center']['tiktok_over_sla']} TikTok SLA breach(es)",
            "Telegram polling: "
            f"{snapshot['telegram_transport']['reason_code']}; "
            f"{snapshot['telegram_transport']['consecutive_failures']} consecutive failure(s); "
            f"retention horizon {snapshot['telegram_transport']['retention_horizon_state']}",
            "YouTube derived metrics: "
            + (
                "accepted"
                if snapshot["safety"]["youtube_derived_metrics_compliance_accepted"]
                else "suppressed pending acceptance"
            ),
            "Private backup: "
            + ("stale" if snapshot["private_backup"]["stale"] else "current")
            + ("; key co-located" if snapshot["private_backup"]["key_colocated"] else ""),
            "Rights outreach: "
            f"{snapshot['rights_outreach']['counts']['drafted']} draft(s), "
            f"{snapshot['rights_outreach']['follow_ups_due']} follow-up(s) due",
            "Creative experiment: "
            f"{snapshot['creative_experiment']['experiment_id']} "
            f"({snapshot['creative_experiment']['status']})",
            "Alerts: " + ", ".join(snapshot["alerts"]),
            "Operator blockers: "
            + "; ".join(
                f"{item['summary']} {item['action']}"
                for item in snapshot["operator_blockers"]
            ),
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
