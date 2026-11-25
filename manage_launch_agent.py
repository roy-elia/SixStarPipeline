"""Install and inspect the private macOS LaunchAgent for this pipeline."""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

from config import get_settings, unknown_env_file_keys
from services.remotion_runtime import RemotionRuntimeError, inspect_remotion_runtime


PROJECT_DIR = Path(__file__).resolve().parent
PYTHON_BIN = PROJECT_DIR / ".venv" / "bin" / "python"
SUPERVISOR_SCRIPT = PROJECT_DIR / "supervisor.py"
PIPELINE_SCRIPT = PROJECT_DIR / "run_pipeline.py"
WATERMARK_CANARY_SCRIPT = PROJECT_DIR / "watermark_canary.py"
OPERATIONS_SCRIPT = PROJECT_DIR / "operations.py"
RUNS_DIR = PROJECT_DIR / "runs"
DEFAULT_LABEL = "com.alcarazattack.pipeline.youtube-to-tiktok"
TIKTOK_TO_YOUTUBE_LABEL = "com.alcarazattack.pipeline.tiktok-to-youtube"
DEFAULT_INTERVAL_SECONDS = 3600
DEFAULT_JITTER_SECONDS = 300
LAUNCHCTL_BIN = Path("/bin/launchctl")
PLUTIL_BIN = Path("/usr/bin/plutil")
XATTR_BIN = Path("/usr/bin/xattr")
_RUNTIME_ENV_PASSTHROUGH = (
    "CLEAN_PLATE_TIMEOUT_SECONDS",
    "CLEAN_PLATE_WORKERS",
    # Where systemd decrypted the Claude key; install-service.sh verifies inside
    # a credential-loading unit and the preflight child needs it to read the key.
    "CREDENTIALS_DIRECTORY",
    "FFMPEG_BIN",
    "FFPROBE_BIN",
    "REMOTION_NODE_BIN",
    "REMOTION_RENDER_TIMEOUT_SECONDS",
    "SOURCE_CREATOR_TEXT_OCR_ENGINE",
    "TMPDIR",
)
_LABEL_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{2,127}$")
_ACCOUNT_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_ROUTE_BY_PRODUCTION_LABEL = {
    DEFAULT_LABEL: "youtube_to_tiktok",
    TIKTOK_TO_YOUTUBE_LABEL: "tiktok_to_youtube",
}


class LaunchAgentError(RuntimeError):
    """Raised when a LaunchAgent operation cannot complete safely."""


@dataclass(frozen=True)
class LaunchAgentSpec:
    """Validated, non-secret LaunchAgent configuration."""

    label: str = DEFAULT_LABEL
    # No default route or accounts. Both were previously defaulted, and a bare
    # "install" silently rebuilt a plist with the wrong route and long-dead
    # source handles - which is exactly how a two-route deployment ended up
    # running the same route twice against accounts that no longer exist.
    # Guessing either of these is worse than refusing to.
    route: str = field(kw_only=True)
    accounts: tuple[str, ...] = field(kw_only=True)
    backup_accounts: tuple[str, ...] = ()
    discovery_mode: str = "profiles"
    interval_seconds: int = DEFAULT_INTERVAL_SECONDS
    jitter_seconds: int = DEFAULT_JITTER_SECONDS
    manage_sidecars: bool = True

    def validate(self) -> None:
        if _LABEL_PATTERN.fullmatch(self.label) is None:
            raise LaunchAgentError("launch agent label is invalid")
        if self.route not in {"youtube_to_tiktok", "tiktok_to_youtube"}:
            raise LaunchAgentError("pipeline route is invalid")
        expected_route = _ROUTE_BY_PRODUCTION_LABEL.get(self.label)
        if expected_route is not None and self.route != expected_route:
            raise LaunchAgentError(
                f"launch agent {self.label} must run route {expected_route}"
            )
        if self.discovery_mode not in {"profiles", "search"}:
            raise LaunchAgentError("discovery mode is invalid")
        if self.discovery_mode == "search":
            if self.route != "tiktok_to_youtube":
                raise LaunchAgentError(
                    "search discovery is supported only for tiktok_to_youtube"
                )
            if self.accounts or self.backup_accounts:
                raise LaunchAgentError(
                    "search discovery cannot include source accounts"
                )
        elif not self.accounts:
            raise LaunchAgentError("profile discovery requires source accounts")
        if any(_ACCOUNT_PATTERN.fullmatch(account) is None for account in self.accounts):
            raise LaunchAgentError("source account list is invalid")
        if any(
            _ACCOUNT_PATTERN.fullmatch(account) is None
            for account in self.backup_accounts
        ):
            raise LaunchAgentError("backup source account list is invalid")
        primary_accounts = {account.casefold() for account in self.accounts}
        if any(
            account.casefold() in primary_accounts for account in self.backup_accounts
        ):
            raise LaunchAgentError(
                "backup source accounts cannot repeat a primary source account"
            )
        if len({account.casefold() for account in self.backup_accounts}) != len(
            self.backup_accounts
        ):
            raise LaunchAgentError("backup source accounts must be unique")
        if self.interval_seconds < 300:
            raise LaunchAgentError("launch interval must be at least 300 seconds")
        if self.jitter_seconds < 0 or self.jitter_seconds >= self.interval_seconds:
            raise LaunchAgentError(
                "launch jitter must be non-negative and below the interval"
            )

    @property
    def supervisor_lock_path(self) -> Path:
        return RUNS_DIR / f"{self.label}.supervisor.lock"

    @property
    def scheduler_lock_path(self) -> Path:
        return RUNS_DIR / f"{self.label}.scheduler.lock"

    @property
    def ping_slug(self) -> str:
        """Name this agent's own check on the external uptime monitor.

        Derived from the label, like the lock paths, so a reinstall keeps two
        routes on two checks without the operator remembering a flag. The
        tokenised base URL stays in `.env`; a slug is not a credential and is
        safe in a plist.
        """

        return self.label.rsplit(".", 1)[-1]

    @property
    def stdout_log_path(self) -> Path:
        return RUNS_DIR / f"{self.label}.stdout.log"

    @property
    def stderr_log_path(self) -> Path:
        return RUNS_DIR / f"{self.label}.stderr.log"


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Manage the private macOS LaunchAgent for the video pipeline."
    )
    parser.add_argument("--label", default=DEFAULT_LABEL)
    commands = parser.add_subparsers(dest="command", required=True)

    install = commands.add_parser(
        "install",
        help="Run preflight, install the LaunchAgent, and start the supervisor.",
    )
    install.add_argument(
        "--route",
        choices=("youtube_to_tiktok", "tiktok_to_youtube"),
        required=True,
        help=(
            "Which direction this supervisor runs. Required: a default here once "
            "rebuilt a two-route deployment into two copies of the same route."
        ),
    )
    verify = commands.add_parser(
        "verify",
        help=(
            "Run the complete deployment-readiness contract without changing "
            "the installed LaunchAgent."
        ),
    )
    verify.add_argument(
        "--route",
        choices=("youtube_to_tiktok", "tiktok_to_youtube"),
        required=True,
    )
    verify.add_argument("--accounts", nargs="+", default=None)
    verify.add_argument("--backup-accounts", nargs="*", default=None)
    verify.add_argument(
        "--discovery-mode",
        choices=("profiles", "search"),
        default=None,
    )
    install.add_argument(
        "--accounts",
        nargs="+",
        default=None,
    )
    install.add_argument(
        "--backup-accounts",
        nargs="*",
        default=None,
        help=(
            "Second-tier source accounts baked into the plist. They are used "
            "only when the primary --accounts produce no publishable candidate "
            "in a cycle."
        ),
    )
    install.add_argument(
        "--discovery-mode",
        choices=("profiles", "search"),
        default=None,
        help=(
            "Use named profiles or bounded TikTok search. Defaults to profiles; "
            "search must be requested explicitly and pass route preflight."
        ),
    )
    install.add_argument(
        "--interval",
        type=int,
        default=DEFAULT_INTERVAL_SECONDS,
        metavar="SECONDS",
    )
    install.add_argument(
        "--jitter",
        type=int,
        default=DEFAULT_JITTER_SECONDS,
        metavar="SECONDS",
    )
    install.add_argument(
        "--no-sidecars",
        action="store_true",
        help=(
            "Do not start the shared Telegram listener or operations dashboard; "
            "use for the second route supervisor."
        ),
    )
    commands.add_parser("status", help="Report the installed service health.")
    commands.add_parser("restart", help="Restart the installed service.")
    commands.add_parser(
        "uninstall",
        help="Unload the service and remove its plist without deleting run data.",
    )
    return parser.parse_args(argv)


def build_program_arguments(spec: LaunchAgentSpec) -> list[str]:
    """Return the shell-free supervisor command stored in the plist."""

    spec.validate()
    pipeline_arguments = [
        "--route",
        spec.route,
        "--discovery-mode",
        spec.discovery_mode,
    ]
    if spec.accounts:
        pipeline_arguments.extend(["--accounts", *spec.accounts])
    if spec.backup_accounts:
        pipeline_arguments.extend(["--backup-accounts", *spec.backup_accounts])
    arguments = [
        str(PYTHON_BIN),
        "-u",
        str(SUPERVISOR_SCRIPT.resolve()),
        "--interval",
        str(spec.interval_seconds),
        "--jitter",
        str(spec.jitter_seconds),
        "--lock-path",
        str(spec.supervisor_lock_path),
        "--scheduler-lock-path",
        str(spec.scheduler_lock_path),
        "--ping-slug",
        spec.ping_slug,
    ]
    if not spec.manage_sidecars:
        arguments.extend(
            ["--no-feedback-worker", "--no-operations-dashboard"]
        )
    arguments.extend(["--", *pipeline_arguments])
    return arguments


def build_plist(
    spec: LaunchAgentSpec,
    *,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Build a credential-free LaunchAgent property list."""

    spec.validate()
    resolved_home = (home_dir or Path.home()).expanduser().resolve()
    return {
        "Label": spec.label,
        "ProgramArguments": build_program_arguments(spec),
        "WorkingDirectory": str(PROJECT_DIR),
        "EnvironmentVariables": {
            "HOME": str(resolved_home),
            "LANG": "en_US.UTF-8",
            "PATH": _safe_runtime_path(),
        },
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": "Background",
        "ThrottleInterval": 30,
        # Must exceed the supervisor's own worst-case stop: one scheduler child
        # grace plus both bounded sidecar graces.
        "ExitTimeOut": 30,
        "Umask": 0o077,
        "StandardOutPath": str(spec.stdout_log_path),
        "StandardErrorPath": str(spec.stderr_log_path),
    }


def launch_agent_path(label: str, *, home_dir: Path | None = None) -> Path:
    if _LABEL_PATTERN.fullmatch(label) is None:
        raise LaunchAgentError("launch agent label is invalid")
    resolved_home = (home_dir or Path.home()).expanduser().resolve()
    return resolved_home / "Library" / "LaunchAgents" / f"{label}.plist"


def preflight_command(spec: LaunchAgentSpec) -> list[str]:
    spec.validate()
    command = [
        str(PYTHON_BIN),
        str(PIPELINE_SCRIPT.resolve()),
        "--route",
        spec.route,
        "--discovery-mode",
        spec.discovery_mode,
    ]
    if spec.accounts:
        command.extend(["--accounts", *spec.accounts])
    if spec.backup_accounts:
        command.extend(["--backup-accounts", *spec.backup_accounts])
    command.append("--preflight-only")
    return command


def install(spec: LaunchAgentSpec) -> dict[str, Any]:
    """Validate, install, bootstrap, and verify the LaunchAgent."""

    spec.validate()
    _validate_local_runtime()
    _run_preflight(spec)
    canary = _run_watermark_canary()
    queue_canary = _run_queue_canary()
    _prepare_private_runtime_files(spec)
    destination = launch_agent_path(spec.label)
    _write_plist(destination, build_plist(spec))
    _run_checked([str(PLUTIL_BIN), "-lint", str(destination)])

    target = _service_target(spec.label)
    _bootout_if_loaded(target)
    _clear_generated_plist_provenance(destination)
    _bootstrap_launch_agent(destination)
    _run_checked([str(LAUNCHCTL_BIN), "enable", target])
    status = _wait_for_healthy(spec.label)
    if not status["healthy"]:
        raise LaunchAgentError(
            "LaunchAgent loaded but the supervisor did not reach a running state"
        )
    return {
        **status,
        "watermark_canary": canary,
        "queue_canary": queue_canary,
        "configuration": deployment_manifest(spec),
    }


def verify(spec: LaunchAgentSpec) -> dict[str, Any]:
    """Exercise every local deployment gate without booting out a service."""

    spec.validate()
    _validate_local_runtime()
    _run_preflight(spec)
    return {
        "ready": True,
        "watermark_canary": _run_watermark_canary(),
        "queue_canary": _run_queue_canary(),
        "configuration": deployment_manifest(spec),
    }


def deployment_manifest(spec: LaunchAgentSpec) -> dict[str, Any]:
    """Return the effective non-secret settings that govern a deployment."""

    settings = get_settings()
    remotion_runtime = inspect_remotion_runtime(PROJECT_DIR / "watermark")
    return {
        "environment": settings.environment,
        "route": spec.route,
        "discovery_mode": spec.discovery_mode,
        "primary_account_count": len(spec.accounts),
        "backup_account_count": len(spec.backup_accounts),
        "mock_services": {
            "scraper": settings.use_mock_scraper,
            "strategist": settings.use_mock_strategist,
            "renderer": settings.use_mock_renderer,
            "telegram": settings.use_mock_telegram,
            "optimizer": settings.use_mock_optimizer,
            "publisher": settings.use_mock_publisher,
        },
        "public_posts_allowed": settings.allow_public_posts,
        "youtube_privacy": settings.youtube_privacy_status,
        "candidate_queue_enabled": settings.candidate_queue_enabled,
        "candidate_queue_target_depth": settings.candidate_queue_target_depth,
        "source_analysis_limits": {
            "candidates": settings.source_analysis_candidate_limit,
            "vision": settings.source_vision_candidate_limit,
            "accepted": settings.source_analysis_accepted_limit,
        },
        "render_targets": {
            "telemetry_enabled": settings.render_telemetry_enabled,
            "success_rate": settings.render_success_target,
            "p95_seconds": settings.render_p95_target_seconds,
        },
        "remotion_runtime": {
            "ready": remotion_runtime.ready,
            "package_lock_sha256": remotion_runtime.package_lock_sha256,
            "declared_dependencies": remotion_runtime.declared_dependencies,
            "installed_dependencies": remotion_runtime.installed_dependencies,
        },
        "creative_experiment": {
            "enabled": settings.creative_experiment_enabled,
            "id": settings.creative_experiment_id,
            "analysis_share": settings.creative_analysis_variant_share,
            "owned_post_measurement_enabled": settings.youtube_performance_enabled,
        },
        "tiktok_delivery": (
            "inbox" if settings.tiktok_draft_route_enabled else "direct"
        ),
    }


def restart(label: str) -> dict[str, Any]:
    destination = launch_agent_path(label)
    if not destination.is_file() or destination.is_symlink():
        raise LaunchAgentError("LaunchAgent is not safely installed")
    _validate_env_contract()
    canary = _run_watermark_canary()
    target = _service_target(label)
    _bootout_if_loaded(target)
    _clear_generated_plist_provenance(destination)
    _run_checked([str(LAUNCHCTL_BIN), "enable", target])
    _bootstrap_launch_agent(destination)
    status = _wait_for_healthy(label)
    if not status["healthy"]:
        raise LaunchAgentError("LaunchAgent restart did not reach a running state")
    return {**status, "watermark_canary": canary}


def uninstall(label: str) -> dict[str, Any]:
    """Unload the service and remove only its generated plist."""

    destination = launch_agent_path(label)
    target = _service_target(label)
    _bootout_if_loaded(target)
    if destination.is_symlink():
        raise LaunchAgentError("refusing to remove a symlinked LaunchAgent plist")
    if destination.exists():
        destination.unlink()
    return {
        "label": label,
        "installed": False,
        "loaded": False,
        "run_data_preserved": True,
    }


def inspect_status(label: str) -> dict[str, Any]:
    """Return a compact health report without exposing environment values."""

    if _LABEL_PATTERN.fullmatch(label) is None:
        raise LaunchAgentError("launch agent label is invalid")
    target = _service_target(label)
    try:
        result = subprocess.run(
            [str(LAUNCHCTL_BIN), "print", target],
            cwd=PROJECT_DIR,
            env=_command_environment(),
            capture_output=True,
            text=True,
            shell=False,
            check=False,
            timeout=15,
        )
    except FileNotFoundError:
        # No launchd on this host (the Linux VM runs the supervisor under
        # systemd), so no LaunchAgent can be loaded. The operations dashboard
        # calls this on every snapshot and must not crash there.
        result = None
    loaded = result is not None and result.returncode == 0
    parsed = _parse_launchctl_output(result.stdout if loaded else "")
    installed_path = launch_agent_path(label)
    installed = installed_path.is_file() and not installed_path.is_symlink()
    state = parsed.get("state")
    pid = parsed.get("pid")
    return {
        "label": label,
        "installed": installed,
        "loaded": loaded,
        "healthy": bool(installed and loaded and state == "running" and pid),
        "state": state,
        "pid": pid,
        "last_exit_code": parsed.get("last_exit_code"),
        "plist": str(installed_path),
        "stdout_log": str(RUNS_DIR / f"{label}.stdout.log"),
        "stderr_log": str(RUNS_DIR / f"{label}.stderr.log"),
        "feedback_log": str(RUNS_DIR / "telegram_feedback_worker.log"),
    }


def _parse_launchctl_output(output: str) -> dict[str, Any]:
    parsed: dict[str, Any] = {}
    patterns = {
        "state": r"^\s*state = ([^\s]+)\s*$",
        "pid": r"^\s*pid = (\d+)\s*$",
        "last_exit_code": r"^\s*last exit code = (-?\d+)\s*$",
    }
    for key, pattern in patterns.items():
        match = re.search(pattern, output, flags=re.MULTILINE)
        if match is None:
            continue
        parsed[key] = int(match.group(1)) if key != "state" else match.group(1)
    return parsed


def _validate_local_runtime() -> None:
    required = (
        PYTHON_BIN,
        SUPERVISOR_SCRIPT,
        PIPELINE_SCRIPT,
        WATERMARK_CANARY_SCRIPT,
        PROJECT_DIR / ".env",
    )
    for path in required:
        if path.is_symlink() and path != PYTHON_BIN:
            raise LaunchAgentError(f"runtime file cannot be a symlink: {path.name}")
        if not path.exists():
            raise LaunchAgentError(f"required runtime file is missing: {path.name}")
    env_path = PROJECT_DIR / ".env"
    metadata = env_path.stat(follow_symlinks=False)
    if metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise LaunchAgentError(".env permissions must be 0600 or stricter")
    if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
        raise LaunchAgentError(".env must be owned by the current user")
    if not os.access(PYTHON_BIN, os.X_OK):
        raise LaunchAgentError("virtual-environment Python is not executable")
    try:
        inspect_remotion_runtime(PROJECT_DIR / "watermark").require_ready()
    except RemotionRuntimeError as exc:
        raise LaunchAgentError(f"Remotion runtime is not ready: {exc}") from None
    _validate_env_contract(env_path)


def _validate_env_contract(env_path: Path | None = None) -> None:
    """Reject settings-shaped typos before a long-lived process caches them."""

    unknown_keys = unknown_env_file_keys(env_path or PROJECT_DIR / ".env")
    if unknown_keys:
        raise LaunchAgentError(
            "unrecognized .env setting key(s): " + ", ".join(unknown_keys)
        )


def _run_preflight(spec: LaunchAgentSpec) -> None:
    result = subprocess.run(
        preflight_command(spec),
        cwd=PROJECT_DIR,
        env=_command_environment(),
        capture_output=True,
        text=True,
        shell=False,
        check=False,
        timeout=300,
    )
    if result.returncode != 0:
        # Prefer the structured reason the preflight prints on stdout. Reading
        # stderr first hides it whenever anything benign writes there - a single
        # settings warning was once enough to report "ignoring 2 unrecognized
        # .env key(s)" as the install failure while the real cause, a missing
        # rights grant, was sitting in the stdout JSON.
        message = ""
        try:
            payload = json.loads(result.stdout or "{}")
        except json.JSONDecodeError:
            payload = {}
        if isinstance(payload, dict) and payload.get("error"):
            message = str(payload["error"])
        message = (
            message
            or (result.stdout or "").strip()
            or (result.stderr or "").strip()
            or "route preflight failed"
        )
        raise LaunchAgentError(message.strip()[-2_000:])


def _run_watermark_canary() -> dict[str, object]:
    """Fail a deployment before bootout unless the configured canary passes."""

    result = subprocess.run(
        [str(PYTHON_BIN), str(WATERMARK_CANARY_SCRIPT), "run"],
        cwd=PROJECT_DIR,
        env=_command_environment(),
        capture_output=True,
        text=True,
        shell=False,
        check=False,
        timeout=1800,
    )
    output = result.stdout if result.returncode == 0 else result.stderr or result.stdout
    payload = _last_json_object(output)
    if not isinstance(payload, dict):
        raise LaunchAgentError("watermark deployment canary returned invalid output")
    status = payload.get("status")
    if result.returncode != 0 or status not in {"passed", "disabled"}:
        reason = str(payload.get("reason") or "watermark deployment canary failed")
        raise LaunchAgentError(reason[-2_000:])
    return payload


def _run_queue_canary() -> dict[str, object]:
    """Verify queue isolation and terminal transitions before deployment."""

    result = subprocess.run(
        [str(PYTHON_BIN), str(OPERATIONS_SCRIPT), "canary", "queue"],
        cwd=PROJECT_DIR,
        env=_command_environment(),
        capture_output=True,
        text=True,
        shell=False,
        check=False,
        timeout=120,
    )
    output = result.stdout if result.returncode == 0 else result.stderr or result.stdout
    payload = _last_json_object(output)
    if result.returncode != 0 or not isinstance(payload, dict) or not payload.get("passed"):
        reason = (
            str(payload.get("error") or payload.get("reason"))
            if isinstance(payload, dict)
            else ""
        )
        raise LaunchAgentError(reason or "candidate queue deployment canary failed")
    return payload


def _last_json_object(output: str) -> dict[str, object] | None:
    """Read either pretty JSON or the final JSON line after benign warnings."""

    try:
        payload = json.loads(output or "{}")
    except json.JSONDecodeError:
        for line in reversed(output.splitlines()):
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                return payload
        return None
    return payload if isinstance(payload, dict) else None


def _prepare_private_runtime_files(spec: LaunchAgentSpec) -> None:
    RUNS_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    RUNS_DIR.chmod(0o700)
    for path in (spec.stdout_log_path, spec.stderr_log_path):
        if path.is_symlink():
            raise LaunchAgentError(f"log file cannot be a symlink: {path.name}")
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(path, flags, 0o600)
        os.close(descriptor)
        path.chmod(0o600)


def _write_plist(destination: Path, payload: dict[str, Any]) -> None:
    if destination.is_symlink():
        raise LaunchAgentError("LaunchAgent plist cannot be a symlink")
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        dir=destination.parent,
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            plistlib.dump(payload, handle, fmt=plistlib.FMT_XML, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        destination.chmod(0o600)
    finally:
        if temporary.exists():
            temporary.unlink()


def _clear_generated_plist_provenance(destination: Path) -> None:
    """Remove inherited provenance from a locally generated user LaunchAgent."""

    expected_parent = (Path.home() / "Library" / "LaunchAgents").resolve()
    if destination.is_symlink() or destination.parent.resolve() != expected_parent:
        raise LaunchAgentError("refusing to alter metadata outside user LaunchAgents")
    metadata = destination.stat(follow_symlinks=False)
    if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
        raise LaunchAgentError("LaunchAgent plist must be owned by the current user")
    if sys.platform != "darwin":
        return
    result = subprocess.run(
        [
            str(XATTR_BIN),
            "-d",
            "com.apple.provenance",
            str(destination),
        ],
        cwd=PROJECT_DIR,
        env=_command_environment(),
        capture_output=True,
        text=True,
        shell=False,
        check=False,
        timeout=15,
    )
    if result.returncode == 0:
        return
    detail = (result.stderr or result.stdout or "").casefold()
    if "no such xattr" in detail:
        return
    raise LaunchAgentError("could not clear inherited LaunchAgent provenance")


def _bootout_if_loaded(target: str) -> None:
    result = subprocess.run(
        [str(LAUNCHCTL_BIN), "bootout", target],
        cwd=PROJECT_DIR,
        env=_command_environment(),
        capture_output=True,
        text=True,
        shell=False,
        check=False,
        timeout=30,
    )
    if result.returncode == 0:
        return
    detail = f"{result.stdout}\n{result.stderr}".lower()
    if "could not find service" in detail or "no such process" in detail:
        return
    raise LaunchAgentError("existing LaunchAgent could not be unloaded safely")


def _run_checked(command: Sequence[str]) -> None:
    result = subprocess.run(
        list(command),
        cwd=PROJECT_DIR,
        env=_command_environment(),
        capture_output=True,
        text=True,
        shell=False,
        check=False,
        timeout=30,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "command failed").strip()
        raise LaunchAgentError(detail[-2_000:])


def _bootstrap_launch_agent(destination: Path) -> None:
    """Bootstrap once, retrying only launchd's observed provenance race."""

    command = [
        str(LAUNCHCTL_BIN),
        "bootstrap",
        _launch_domain(),
        str(destination),
    ]
    # Under two seconds of patience lost this race three times in one evening,
    # and each loss left the agent booted out with the pipeline silently
    # stopped. Re-running the same command moments later always worked, so the
    # answer is to keep waiting rather than to hand the operator the failure.
    retry_delays = (0.25, 0.5, 1.0, 2.0, 4.0)
    for attempt in range(len(retry_delays) + 1):
        try:
            _run_checked(command)
            return
        except LaunchAgentError as exc:
            is_metadata_race = (
                sys.platform == "darwin"
                and "bootstrap failed: 5: input/output error"
                in str(exc).casefold()
            )
            if not is_metadata_race:
                raise
            if attempt == len(retry_delays):
                # The bootout already happened, so this is not merely a command
                # that failed: nothing is running now, and saying so is the
                # difference between a retry and an outage nobody notices.
                raise LaunchAgentError(
                    f"{exc}; the LaunchAgent is not running after "
                    f"{len(retry_delays) + 1} bootstrap attempts. Re-run this "
                    "command, then confirm with `manage_launch_agent.py status`."
                ) from exc
            time.sleep(retry_delays[attempt])
            _clear_generated_plist_provenance(destination)


def _wait_for_healthy(label: str, timeout_seconds: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    status = inspect_status(label)
    while not status["healthy"] and time.monotonic() < deadline:
        time.sleep(0.25)
        status = inspect_status(label)
    return status


def _launch_domain() -> str:
    return f"gui/{os.getuid()}"


def _service_target(label: str) -> str:
    return f"{_launch_domain()}/{label}"


def _command_environment() -> dict[str, str]:
    environment = {
        "HOME": str(Path.home().resolve()),
        "LANG": "en_US.UTF-8",
        "PATH": _safe_runtime_path(),
    }
    for name in _RUNTIME_ENV_PASSTHROUGH:
        if value := os.environ.get(name):
            environment[name] = value
    return environment


def _safe_runtime_path() -> str:
    return os.pathsep.join(
        (
            str((PROJECT_DIR / ".venv" / "bin").resolve()),
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        )
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.command in {"install", "verify"}:
            accounts = tuple(args.accounts or ())
            discovery_mode = args.discovery_mode or "profiles"
            spec = LaunchAgentSpec(
                label=args.label,
                route=args.route,
                accounts=accounts,
                backup_accounts=tuple(args.backup_accounts or ()),
                discovery_mode=discovery_mode,
                interval_seconds=(
                    args.interval
                    if args.command == "install"
                    else DEFAULT_INTERVAL_SECONDS
                ),
                jitter_seconds=(
                    args.jitter
                    if args.command == "install"
                    else DEFAULT_JITTER_SECONDS
                ),
                manage_sidecars=(
                    not args.no_sidecars if args.command == "install" else True
                ),
            )
            result = install(spec) if args.command == "install" else verify(spec)
        elif args.command == "status":
            result = inspect_status(args.label)
        elif args.command == "restart":
            result = restart(args.label)
        else:
            result = uninstall(args.label)
    except (LaunchAgentError, OSError, subprocess.SubprocessError) as exc:
        print(
            json.dumps(
                {"ok": False, "error": str(exc)},
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return 1
    print(json.dumps({"ok": True, **result}, indent=2, sort_keys=True))
    if args.command == "status" and not result["healthy"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
