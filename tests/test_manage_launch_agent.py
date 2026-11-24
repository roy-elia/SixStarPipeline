"""Hermetic tests for the macOS LaunchAgent manager."""

from __future__ import annotations

import json
import plistlib
from pathlib import Path
from types import SimpleNamespace

import pytest

import manage_launch_agent as launch_agent


def _spec(**updates: object) -> launch_agent.LaunchAgentSpec:
    values: dict[str, object] = {
        "label": "com.example.pipeline.youtube-to-tiktok",
        "route": "youtube_to_tiktok",
        "accounts": ("account_one", "account_two"),
        "discovery_mode": "profiles",
        "interval_seconds": 3600,
        "jitter_seconds": 300,
    }
    values.update(updates)
    return launch_agent.LaunchAgentSpec(**values)


def test_plist_is_shell_free_private_and_contains_no_credentials(
    tmp_path: Path,
) -> None:
    payload = launch_agent.build_plist(_spec(), home_dir=tmp_path)
    arguments = payload["ProgramArguments"]
    serialized = plistlib.dumps(payload).decode("utf-8")

    assert arguments[0] == str(launch_agent.PYTHON_BIN)
    assert arguments[1:3] == [
        "-u",
        str(launch_agent.SUPERVISOR_SCRIPT.resolve()),
    ]
    assert "--route" in arguments
    assert "youtube_to_tiktok" in arguments
    assert arguments[arguments.index("--discovery-mode") + 1] == "profiles"
    assert arguments[arguments.index("--scheduler-lock-path") + 1] == str(
        _spec().scheduler_lock_path
    )
    assert payload["KeepAlive"] is True
    assert payload["RunAtLoad"] is True
    # launchd SIGKILLs at ExitTimeOut, and the detached sidecars would survive as
    # orphans; the budget must cover one scheduler grace plus both sidecar graces.
    assert payload["ExitTimeOut"] >= 10 + (2 * 3)
    assert payload["Umask"] == 0o077
    assert payload["WorkingDirectory"] == str(launch_agent.PROJECT_DIR)
    assert "TOKEN" not in serialized
    assert "SECRET" not in serialized
    assert ".env" not in serialized


def test_preflight_command_is_bounded_to_requested_route() -> None:
    command = launch_agent.preflight_command(_spec())

    assert command[:2] == [
        str(launch_agent.PYTHON_BIN),
        str(launch_agent.PIPELINE_SCRIPT.resolve()),
    ]
    assert command[-1] == "--preflight-only"
    assert command[command.index("--route") + 1] == "youtube_to_tiktok"
    assert command[command.index("--accounts") + 1 : -1] == [
        "account_one",
        "account_two",
    ]


def test_tiktok_search_service_uses_bounded_search_without_fake_accounts() -> None:
    spec = _spec(
        label="com.example.pipeline.tiktok-to-youtube",
        route="tiktok_to_youtube",
        accounts=(),
        discovery_mode="search",
    )

    arguments = launch_agent.build_program_arguments(spec)
    preflight = launch_agent.preflight_command(spec)

    assert arguments[arguments.index("--discovery-mode") + 1] == "search"
    assert "--accounts" not in arguments
    assert preflight[preflight.index("--discovery-mode") + 1] == "search"
    assert "--accounts" not in preflight


def test_each_launch_agent_uses_an_independent_scheduler_lock() -> None:
    first = _spec(label="com.example.pipeline.youtube-to-tiktok")
    second = _spec(
        label="com.example.pipeline.tiktok-to-youtube",
        route="tiktok_to_youtube",
    )

    assert first.scheduler_lock_path != second.scheduler_lock_path
    assert first.scheduler_lock_path.name.endswith(".scheduler.lock")
    assert second.scheduler_lock_path.name.endswith(".scheduler.lock")


def test_each_launch_agent_beats_to_its_own_uptime_check() -> None:
    """One shared check stays green while the other route is dead."""

    first = launch_agent.build_program_arguments(
        _spec(label="com.example.pipeline.youtube-to-tiktok")
    )
    second = launch_agent.build_program_arguments(
        _spec(label="com.example.pipeline.tiktok-to-youtube", route="tiktok_to_youtube")
    )

    assert (
        first[first.index("--ping-slug") + 1] == "youtube-to-tiktok"
    )
    assert (
        second[second.index("--ping-slug") + 1] == "tiktok-to-youtube"
    )
    # Supervisor flags only; the pipeline never sees it.
    assert first.index("--ping-slug") < first.index("--")


def test_secondary_route_can_disable_shared_sidecars() -> None:
    spec = _spec(
        label="com.example.pipeline.youtube-to-tiktok",
        manage_sidecars=False,
    )

    arguments = launch_agent.build_program_arguments(spec)

    separator = arguments.index("--")
    assert "--no-feedback-worker" in arguments[:separator]
    assert "--no-operations-dashboard" in arguments[:separator]
    assert "--no-feedback-worker" not in arguments[separator:]


def test_plist_bakes_the_backup_account_tier_after_the_primary_accounts(
    tmp_path: Path,
) -> None:
    """Scheduled runs must carry both tiers, and the plist stays credential-free."""

    spec = _spec(backup_accounts=("backup_one", "backup_two"))
    payload = launch_agent.build_plist(spec, home_dir=tmp_path)
    arguments = payload["ProgramArguments"]
    serialized = plistlib.dumps(payload).decode("utf-8")

    primary_index = arguments.index("--accounts")
    backup_index = arguments.index("--backup-accounts")
    assert primary_index < backup_index
    assert arguments[primary_index + 1 : backup_index] == [
        "account_one",
        "account_two",
    ]
    assert arguments[backup_index + 1 :] == ["backup_one", "backup_two"]
    assert "TOKEN" not in serialized
    assert "SECRET" not in serialized
    assert ".env" not in serialized

    command = launch_agent.preflight_command(spec)
    assert command[command.index("--backup-accounts") + 1 : -1] == [
        "backup_one",
        "backup_two",
    ]


def test_plist_omits_the_backup_flag_when_no_backup_tier_is_configured(
    tmp_path: Path,
) -> None:
    arguments = launch_agent.build_plist(_spec(), home_dir=tmp_path)[
        "ProgramArguments"
    ]

    assert "--backup-accounts" not in arguments


def test_spec_rejects_unsafe_or_overactive_backup_accounts() -> None:
    with pytest.raises(launch_agent.LaunchAgentError, match="backup source account"):
        _spec(backup_accounts=("bad;backup",)).validate()
    with pytest.raises(launch_agent.LaunchAgentError, match="cannot repeat"):
        _spec(backup_accounts=("Account_One",)).validate()
    with pytest.raises(launch_agent.LaunchAgentError, match="must be unique"):
        _spec(backup_accounts=("dup", "DUP")).validate()
    with pytest.raises(launch_agent.LaunchAgentError, match="cannot include"):
        _spec(
            route="tiktok_to_youtube",
            discovery_mode="search",
            accounts=(),
            backup_accounts=("backup_one",),
        ).validate()


def test_spec_rejects_unsafe_or_overactive_values() -> None:
    with pytest.raises(launch_agent.LaunchAgentError, match="label"):
        _spec(label="../../unsafe").validate()
    with pytest.raises(launch_agent.LaunchAgentError, match="account"):
        _spec(accounts=("valid", "bad;account")).validate()
    with pytest.raises(launch_agent.LaunchAgentError, match="cannot include"):
        _spec(
            route="tiktok_to_youtube",
            discovery_mode="search",
            accounts=("not-used",),
        ).validate()
    with pytest.raises(launch_agent.LaunchAgentError, match="only for"):
        _spec(discovery_mode="search", accounts=()).validate()
    with pytest.raises(launch_agent.LaunchAgentError, match="at least 300"):
        _spec(interval_seconds=30).validate()
    with pytest.raises(launch_agent.LaunchAgentError, match="below the interval"):
        _spec(jitter_seconds=3600).validate()


def test_production_launch_agent_labels_cannot_run_the_other_route() -> None:
    with pytest.raises(launch_agent.LaunchAgentError, match="must run route"):
        _spec(
            label=launch_agent.DEFAULT_LABEL,
            route="tiktok_to_youtube",
            discovery_mode="search",
            accounts=(),
        ).validate()
    with pytest.raises(launch_agent.LaunchAgentError, match="must run route"):
        _spec(
            label=launch_agent.TIKTOK_TO_YOUTUBE_LABEL,
            route="youtube_to_tiktok",
        ).validate()


def test_private_plist_writer_rejects_symlink_and_uses_0600(
    tmp_path: Path,
) -> None:
    destination = tmp_path / "agent.plist"
    launch_agent._write_plist(destination, launch_agent.build_plist(_spec()))

    assert destination.stat().st_mode & 0o777 == 0o600
    assert plistlib.loads(destination.read_bytes())["Label"] == _spec().label

    outside = tmp_path / "outside.plist"
    outside.write_text("preserve", encoding="utf-8")
    destination.unlink()
    destination.symlink_to(outside)
    with pytest.raises(launch_agent.LaunchAgentError, match="symlink"):
        launch_agent._write_plist(destination, launch_agent.build_plist(_spec()))
    assert outside.read_text(encoding="utf-8") == "preserve"


def test_generated_plist_provenance_cleanup_is_scoped_to_user_launchagents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    destination = home / "Library" / "LaunchAgents" / "agent.plist"
    destination.parent.mkdir(parents=True)
    destination.write_text("generated", encoding="utf-8")
    calls: list[object] = []

    monkeypatch.setattr(
        launch_agent.Path,
        "home",
        classmethod(lambda cls: home),
    )
    monkeypatch.setattr(launch_agent.sys, "platform", "darwin")
    monkeypatch.setattr(
        launch_agent.subprocess,
        "run",
        lambda *args, **kwargs: (
            calls.append((args, kwargs))
            or SimpleNamespace(returncode=0, stderr="", stdout="")
        ),
    )

    launch_agent._clear_generated_plist_provenance(destination)

    command = calls[0][0][0]
    assert command == [
        str(launch_agent.XATTR_BIN),
        "-d",
        "com.apple.provenance",
        str(destination),
    ]
    assert calls[0][1]["shell"] is False
    with pytest.raises(launch_agent.LaunchAgentError, match="outside"):
        launch_agent._clear_generated_plist_provenance(tmp_path / "other.plist")


def test_restart_clears_provenance_after_bootout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    destination = tmp_path / "agent.plist"
    destination.write_text("generated", encoding="utf-8")
    calls: list[str] = []

    monkeypatch.setattr(
        launch_agent,
        "launch_agent_path",
        lambda label: destination,
    )
    monkeypatch.setattr(
        launch_agent,
        "_run_watermark_canary",
        lambda: calls.append("canary") or {"status": "passed"},
    )
    monkeypatch.setattr(
        launch_agent,
        "_bootout_if_loaded",
        lambda target: calls.append("bootout"),
    )
    monkeypatch.setattr(
        launch_agent,
        "_clear_generated_plist_provenance",
        lambda path: calls.append("clear"),
    )
    monkeypatch.setattr(
        launch_agent,
        "_run_checked",
        lambda command: calls.append(command[1]),
    )
    monkeypatch.setattr(
        launch_agent,
        "_wait_for_healthy",
        lambda label: {"healthy": True},
    )

    result = launch_agent.restart("com.example.pipeline")

    assert result == {
        "healthy": True,
        "watermark_canary": {"status": "passed"},
    }
    assert calls == ["canary", "bootout", "clear", "enable", "bootstrap"]


def test_restart_keeps_running_agent_loaded_when_canary_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    destination = tmp_path / "agent.plist"
    destination.write_text("generated", encoding="utf-8")
    bootouts: list[str] = []

    monkeypatch.setattr(launch_agent, "launch_agent_path", lambda label: destination)
    monkeypatch.setattr(
        launch_agent,
        "_run_watermark_canary",
        lambda: (_ for _ in ()).throw(
            launch_agent.LaunchAgentError("watermark repair failed")
        ),
    )
    monkeypatch.setattr(launch_agent, "_bootout_if_loaded", bootouts.append)

    with pytest.raises(launch_agent.LaunchAgentError, match="watermark repair failed"):
        launch_agent.restart("com.example.pipeline")

    assert bootouts == []


@pytest.mark.parametrize("status", ["passed", "disabled"])
def test_watermark_canary_accepts_only_success_or_an_explicit_disable(
    status: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, object] = {}

    def run(*args, **kwargs):
        observed.update({"args": args, "kwargs": kwargs})
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"status": status}),
            stderr="",
        )

    monkeypatch.setattr(launch_agent.subprocess, "run", run)

    assert launch_agent._run_watermark_canary() == {"status": status}
    assert observed["args"] == (
        [
            str(launch_agent.PYTHON_BIN),
            str(launch_agent.WATERMARK_CANARY_SCRIPT),
            "run",
        ],
    )
    assert observed["kwargs"]["shell"] is False
    assert observed["kwargs"]["timeout"] == 1800


def test_watermark_canary_surfaces_structured_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        launch_agent.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=(
                "ignored unknown setting\n"
                + json.dumps(
                    {"status": "failed", "reason": "cold detector missed fixture"}
                )
            ),
        ),
    )

    with pytest.raises(launch_agent.LaunchAgentError, match="cold detector missed"):
        launch_agent._run_watermark_canary()


def test_bootstrap_retries_only_launchd_provenance_race(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    destination = tmp_path / "agent.plist"
    attempts = 0
    cleanup: list[Path] = []

    def run_checked(command: list[str]) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise launch_agent.LaunchAgentError(
                "Bootstrap failed: 5: Input/output error"
            )

    monkeypatch.setattr(launch_agent.sys, "platform", "darwin")
    monkeypatch.setattr(launch_agent, "_run_checked", run_checked)
    monkeypatch.setattr(
        launch_agent,
        "_clear_generated_plist_provenance",
        cleanup.append,
    )
    monkeypatch.setattr(launch_agent.time, "sleep", lambda seconds: None)

    launch_agent._bootstrap_launch_agent(destination)

    assert attempts == 2
    assert cleanup == [destination]


def test_bootstrap_uses_bounded_backoff_while_launchd_releases_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    destination = tmp_path / "agent.plist"
    attempts = 0
    delays: list[float] = []

    def run_checked(command: list[str]) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 4:
            raise launch_agent.LaunchAgentError(
                "Bootstrap failed: 5: Input/output error"
            )

    monkeypatch.setattr(launch_agent.sys, "platform", "darwin")
    monkeypatch.setattr(launch_agent, "_run_checked", run_checked)
    monkeypatch.setattr(
        launch_agent,
        "_clear_generated_plist_provenance",
        lambda path: None,
    )
    monkeypatch.setattr(launch_agent.time, "sleep", delays.append)

    launch_agent._bootstrap_launch_agent(destination)

    assert attempts == 4
    assert delays == [0.25, 0.5, 1.0]


def test_bootstrap_outlasts_a_race_that_runs_past_the_first_seconds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under two seconds of patience lost this race three times in one evening.

    Each failure left the agent booted out and the pipeline silently stopped,
    and each was fixed by running the same command again moments later.
    """

    destination = tmp_path / "agent.plist"
    attempts = 0
    delays: list[float] = []

    def run_checked(command: list[str]) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 6:
            raise launch_agent.LaunchAgentError(
                "Bootstrap failed: 5: Input/output error"
            )

    monkeypatch.setattr(launch_agent.sys, "platform", "darwin")
    monkeypatch.setattr(launch_agent, "_run_checked", run_checked)
    monkeypatch.setattr(
        launch_agent,
        "_clear_generated_plist_provenance",
        lambda path: None,
    )
    monkeypatch.setattr(launch_agent.time, "sleep", delays.append)

    launch_agent._bootstrap_launch_agent(destination)

    assert attempts == 6
    assert sum(delays) >= 5.0


def test_a_lost_bootstrap_race_says_the_agent_is_not_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """"Bootstrap failed: 5" does not tell an operator the pipeline is down."""

    destination = tmp_path / "agent.plist"

    def run_checked(command: list[str]) -> None:
        raise launch_agent.LaunchAgentError("Bootstrap failed: 5: Input/output error")

    monkeypatch.setattr(launch_agent.sys, "platform", "darwin")
    monkeypatch.setattr(launch_agent, "_run_checked", run_checked)
    monkeypatch.setattr(
        launch_agent,
        "_clear_generated_plist_provenance",
        lambda path: None,
    )
    monkeypatch.setattr(launch_agent.time, "sleep", lambda _seconds: None)

    with pytest.raises(launch_agent.LaunchAgentError) as raised:
        launch_agent._bootstrap_launch_agent(destination)

    assert "not running" in str(raised.value)


def test_launchctl_status_parser_extracts_health_fields() -> None:
    parsed = launch_agent._parse_launchctl_output(
        """
        state = running
        pid = 4242
        last exit code = 21
        """
    )

    assert parsed == {
        "state": "running",
        "pid": 4242,
        "last_exit_code": 21,
    }


def test_install_refuses_to_guess_a_route_or_source_accounts() -> None:
    """A default route once rebuilt a two-route deployment into one route twice.

    Both agents ended up on youtube_to_tiktok, aimed at source handles that no
    longer existed, because a bare ``install`` silently supplied its own. There
    is no safe guess for either value, so the parser must demand them.
    """

    with pytest.raises(SystemExit):
        launch_agent.parse_args(["install"])
    with pytest.raises(SystemExit):
        launch_agent.parse_args(["install", "--accounts", "someone"])

    namespace = launch_agent.parse_args(
        ["install", "--route", "tiktok_to_youtube", "--accounts", "someone"]
    )
    assert namespace.route == "tiktok_to_youtube"

    with pytest.raises(TypeError):
        launch_agent.LaunchAgentSpec()


def test_install_does_not_invent_profiles_or_implicitly_select_search(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    called: list[launch_agent.LaunchAgentSpec] = []

    def capture(spec: launch_agent.LaunchAgentSpec) -> dict[str, object]:
        called.append(spec)
        spec.validate()
        return {"healthy": True}

    monkeypatch.setattr(launch_agent, "install", capture)

    assert (
        launch_agent.main(
            [
                "--label",
                launch_agent.TIKTOK_TO_YOUTUBE_LABEL,
                "install",
                "--route",
                "tiktok_to_youtube",
            ]
        )
        == 1
    )
    assert called[0].discovery_mode == "profiles"
    assert called[0].accounts == ()
    assert "profile discovery requires source accounts" in capsys.readouterr().err


def test_preflight_failure_reports_the_reason_not_an_unrelated_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading stderr first hid the real cause behind a benign settings warning.

    The preflight prints a structured reason on stdout. A single unrelated line
    on stderr was once enough to report "ignoring 2 unrecognized .env key(s)" as
    the install failure while the actual cause - a missing rights grant - sat
    unread in the stdout payload.
    """

    class _Result:
        returncode = 21
        stdout = json.dumps(
            {"ready": False, "error": "ValueError: named source profile(s) lack a grant"}
        )
        stderr = "ignoring 2 unrecognized .env key(s) that match no setting: A, B"

    monkeypatch.setattr(launch_agent.subprocess, "run", lambda *a, **k: _Result())

    with pytest.raises(launch_agent.LaunchAgentError) as excinfo:
        launch_agent._run_preflight(
            _spec(route="youtube_to_tiktok", accounts=("someone",))
        )

    assert "lack a grant" in str(excinfo.value)
    assert "unrecognized" not in str(excinfo.value)


def test_env_contract_turns_settings_typos_into_deployment_failures(
    tmp_path: Path,
) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text(
        "MOCK_MODE=true\nCREATIVE_EXPERMENT_ENABLED=true\n",
        encoding="utf-8",
    )

    with pytest.raises(launch_agent.LaunchAgentError) as excinfo:
        launch_agent._validate_env_contract(env_path)

    assert "CREATIVE_EXPERMENT_ENABLED" in str(excinfo.value)


def test_verify_runs_every_local_gate_without_mutating_launchd(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        launch_agent,
        "_validate_local_runtime",
        lambda: calls.append("runtime"),
    )
    monkeypatch.setattr(
        launch_agent,
        "_run_preflight",
        lambda _spec: calls.append("preflight"),
    )
    monkeypatch.setattr(
        launch_agent,
        "_run_watermark_canary",
        lambda: calls.append("watermark") or {"status": "passed"},
    )
    monkeypatch.setattr(
        launch_agent,
        "_run_queue_canary",
        lambda: calls.append("queue") or {"passed": True},
    )
    monkeypatch.setattr(
        launch_agent,
        "deployment_manifest",
        lambda _spec: calls.append("manifest") or {"environment": "development"},
    )

    result = launch_agent.verify(_spec())

    assert result == {
        "ready": True,
        "watermark_canary": {"status": "passed"},
        "queue_canary": {"passed": True},
        "configuration": {"environment": "development"},
    }
    assert calls == ["runtime", "preflight", "watermark", "queue", "manifest"]


def test_command_environment_preserves_bounded_linux_runtime_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SOURCE_CREATOR_TEXT_OCR_ENGINE", "tesseract")
    monkeypatch.setenv("CLEAN_PLATE_WORKERS", "1")
    monkeypatch.setenv("UNRELATED_SECRET", "do-not-copy")

    environment = launch_agent._command_environment()

    assert environment["SOURCE_CREATOR_TEXT_OCR_ENGINE"] == "tesseract"
    assert environment["CLEAN_PLATE_WORKERS"] == "1"
    assert "UNRELATED_SECRET" not in environment


def test_command_environment_keeps_the_systemd_credential_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """install-service.sh runs verify inside a credential-loading unit; the
    preflight child must still find the key there."""

    directory = "/run/credentials/run-u123.service"
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", directory)

    environment = launch_agent._command_environment()

    assert environment["CREDENTIALS_DIRECTORY"] == directory


def test_status_reports_not_loaded_on_a_host_without_launchd(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The Linux VM has no launchctl; status must say so instead of crashing."""

    monkeypatch.setattr(launch_agent, "LAUNCHCTL_BIN", tmp_path / "no-launchctl")

    status = launch_agent.inspect_status(
        "com.alcarazattack.pipeline.tiktok-to-youtube"
    )

    assert status["loaded"] is False
    assert status["healthy"] is False
    assert status["pid"] is None
