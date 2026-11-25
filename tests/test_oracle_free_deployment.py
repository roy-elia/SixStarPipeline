"""Static safety checks for the Oracle Always Free deployment."""

from __future__ import annotations

import subprocess
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEPLOY_DIR = PROJECT_ROOT / "deploy" / "oracle-free"


def test_shell_scripts_parse() -> None:
    for name in (
        "bootstrap.sh",
        "install-service.sh",
        "install-digest-timer.sh",
        "install-performance-review-timer.sh",
        "install-backup-timer.sh",
        "pull-backups.sh",
        "verify.sh",
    ):
        result = subprocess.run(
            ["bash", "-n", str(DEPLOY_DIR / name)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr


def _rendered_ollama_unit() -> str:
    """The unit as the installer renders it for today's Ollama configuration."""

    from config import Settings
    from services.systemd_unit import render_pipeline_unit, unit_needs

    return render_pipeline_unit(
        (DEPLOY_DIR / "sixstar-pipeline.service.in").read_text(),
        unit_needs(
            Settings(
                _env_file=None,
                llm_provider="ollama",
                source_analysis_enabled=True,
                source_vision_enabled=True,
            )
        ),
        project_root="/home/ubuntu/AlcarazAttackPipeline",
        user="ubuntu",
        group="ubuntu",
        home="/home/ubuntu",
    )


def test_service_is_linux_bounded_and_matches_live_route() -> None:
    template = (DEPLOY_DIR / "sixstar-pipeline.service.in").read_text()
    assert "User=@@SERVICE_USER@@" in template
    service = _rendered_ollama_unit()

    assert "User=ubuntu" in service
    assert "@@" not in service
    assert "UMask=0077" in service
    assert "NoNewPrivileges=true" in service
    assert "SOURCE_CREATOR_TEXT_OCR_ENGINE=tesseract" in service
    assert "CLEAN_PLATE_WORKERS=1" in service
    # CPU-only vision needs minutes per call; 120 s timed out every request.
    assert "SOURCE_VISION_TIMEOUT_SECONDS=900" in service
    assert "SOURCE_VISION_CANDIDATE_LIMIT=2" in service
    assert "--route tiktok_to_youtube" in service
    assert "--accounts example_creator_v example_creator_w example_creator_x" in service
    assert "--backup-accounts" not in service
    # Never the tennis unit's locks: the two supervisors share one VM.
    assert "runs/com.sixstar.pipeline.tiktok-to-youtube.supervisor.lock" in service
    assert "com.alcarazattack" not in service
    assert "--pipeline-timeout 5400" in service
    # A deliberate stop (SIGTERM -> exit 130) must not leave the unit failed.
    assert "SuccessExitStatus=130" in service
    assert "TOKEN=" not in service
    assert "SECRET=" not in service


def test_unit_yields_to_the_tennis_pipeline() -> None:
    service = _rendered_ollama_unit()

    # Tennis keeps the default weight of 100 on both resources.
    assert "CPUWeight=20" in service
    assert "IOWeight=20" in service
    assert "Nice=10" in service
    assert "MemoryMax=4G" in service
    assert "TMPDIR=/var/tmp/sixstar-pipeline" in service


def test_installer_refuses_the_tennis_checkout_and_a_private_render_lock() -> None:
    installer = (DEPLOY_DIR / "install-service.sh").read_text()

    assert 'SERVICE_NAME="sixstar-pipeline.service"' in installer
    assert 'TENNIS_SERVICE_NAME="alcaraz-attack-pipeline.service"' in installer
    assert '"$tennis_root" == "$PROJECT_ROOT"' in installer
    assert 'expected_lock="$tennis_root/watermark/.cache/render.lock"' in installer
    # The guard runs before anything is installed.
    assert installer.index("expected_lock=") < installer.index("install -d -o")
    assert installer.index("expected_lock=") < installer.index('install -m 0644 "$rendered"')


def test_bootstrap_refuses_the_shared_vm_and_cotenant_setup_stays_unprivileged() -> None:
    bootstrap = (DEPLOY_DIR / "bootstrap.sh").read_text()
    setup = (DEPLOY_DIR / "setup-cotenant.sh").read_text()

    guard = bootstrap.index("systemctl cat alcaraz-attack-pipeline.service")
    assert guard < bootstrap.index("apt-get update")
    commands = [line.strip() for line in setup.splitlines() if not line.strip().startswith("#")]
    for forbidden in ("sudo ", "apt-get", "systemctl enable", "systemctl start", "ollama ", "swapon"):
        assert not any(line.startswith(forbidden) for line in commands), forbidden
    assert 'if [[ "$(id -u)" -eq 0 ]]' in setup


def test_installer_never_enables_or_starts_the_unit() -> None:
    installer = (DEPLOY_DIR / "install-service.sh").read_text()
    commands = [
        line.strip()
        for line in installer.splitlines()
        if line.strip().startswith("systemctl ")
    ]

    # Enabling alone would start the unit on the next reboot.
    assert "systemctl daemon-reload" in commands
    assert not any(
        command.startswith(("systemctl enable", "systemctl start", "systemctl restart"))
        for command in commands
    )
    assert "--start" not in installer
    # Verification runs with the unit's own environment, rendered by the same
    # code, which carries the tesseract OCR engine.
    assert 'render_unit.py" environment' in installer
    assert 'env "${environment[@]}" "${verify_command[@]}"' in installer
    from config import Settings
    from services.systemd_unit import service_environment, unit_needs

    pairs = service_environment(
        unit_needs(Settings(_env_file=None)), project_root="/p", home="/h"
    )
    assert ("SOURCE_CREATOR_TEXT_OCR_ENGINE", "tesseract") in pairs


def test_installer_requires_a_claimed_publisher_host_before_verifying() -> None:
    installer = (DEPLOY_DIR / "install-service.sh").read_text()

    status = installer.index("manage_publisher_host.py\" status")
    assert status < installer.index(" verify ")
    assert '"this_machine_publishes") is True' in installer


def test_env_template_is_linux_and_opt_in() -> None:
    template = (DEPLOY_DIR / "oracle.env.example").read_text()
    settings = {
        line.split("=", 1)[0]: line.split("=", 1)[1]
        for line in template.splitlines()
        if line and not line.startswith("#")
    }

    assert settings == {
        "SOURCE_CREATOR_TEXT_OCR_ENGINE": "tesseract",
        "TIKTOK_DOWNLOAD_IMPERSONATION_ENABLED": "false",
        "PUBLISHER_HOST_GUARD_OVERRIDE": "false",
    }
    assert "TOKEN" not in template.upper().replace("TIKTOK", "")


def test_sixstar_env_template_validates_and_keeps_the_cotenant_rules() -> None:
    from config import Settings
    from models import Platform

    values = {
        line.split("=", 1)[0].lower(): line.split("=", 1)[1]
        for line in (DEPLOY_DIR / "sixstar.env.example").read_text().splitlines()
        if line and not line.startswith("#")
    }
    # Secrets are typed by hand on the VM; the template carries none.
    assert not any("token" in key or "secret" in key for key in values)
    settings = Settings(
        _env_file=None,
        **values,
        telegram_bot_token="1:test",
        telegram_chat_id="1",
        telegram_allowed_user_ids="1",
        youtube_client_id="test.apps.googleusercontent.com",
        youtube_client_secret="test",
        youtube_expected_channel_id="UC" + "a" * 22,
    )

    assert settings.environment == "production"
    assert settings.channel_monetized is False
    assert settings.rights_require_commercial_use is False
    assert settings.source_vision_enabled is False
    assert settings.publisher_require_private_first_post is True
    # Discovery from the named creators is local and free, never the paid scraper.
    assert settings.tiktok_discovery_provider == "yt_dlp"
    assert settings.oauth_refresh_enabled is True
    # Tennis features, without colliding with the tennis service.
    assert settings.candidate_queue_enabled is True
    assert settings.candidate_preparation_window_start.strftime("%H:%M") == "14:00"
    assert settings.operations_dashboard_port != 8787
    assert settings.performance_review_enabled is True
    assert settings.review_second_opinion_enabled is True
    assert settings.discovery_may_use_paid_provider(Platform.TIKTOK) is False
    assert settings.remotion_render_concurrency == 1
    assert str(settings.remotion_render_lock_path) == (
        "/home/ubuntu/AlcarazAttackPipeline/watermark/.cache/render.lock"
    )
    assert settings.approved_source_accounts == {"example_creator_v", "example_creator_w", "example_creator_x"}


def test_sixstar_runbook_never_bootstraps_or_touches_the_tennis_unit() -> None:
    runbook = (DEPLOY_DIR / "SIXSTAR_COTENANT.md").read_text()

    steps = [
        "setup-cotenant.sh",
        "sixstar.env.example",
        "manage_rights.py add",
        "authorize_youtube.py --no-browser",
        "manage_publisher_host.py claim --force",
        "--preflight-only",
        "sudo deploy/oracle-free/install-service.sh",
        "sudo systemctl enable --now sixstar-pipeline.service",
    ]
    positions = [runbook.index(step) for step in steps]
    assert positions == sorted(positions)
    assert "--commercial-use-allowed" not in runbook
    for line in runbook.splitlines():
        if "alcaraz-attack-pipeline.service" in line and "systemctl" in line:
            assert "systemctl status" in line


def test_runbook_orders_the_cutover() -> None:
    runbook = (DEPLOY_DIR / "README.md").read_text()

    steps = [
        "manage_launch_agent.py \\\n  --label com.alcarazattack.pipeline.tiktok-to-youtube uninstall",
        "manage_publisher_host.py handoff",
        "backup_private_state.py extract",
        "manage_publisher_host.py claim",
        "sudo ./deploy/oracle-free/install-service.sh",
        "sudo systemctl enable --now alcaraz-attack-pipeline.service",
    ]
    positions = [runbook.index(step) for step in steps]
    assert positions == sorted(positions)
    assert "PUBLISHER_HOST_GUARD_OVERRIDE" in runbook
    assert "pip install -r requirements-impersonation.txt" in runbook
    assert "--confirm-host" in runbook
    assert "deploy/oracle-free/verify.sh" in runbook


def test_bootstrap_targets_free_arm_shape_constraints() -> None:
    bootstrap = (DEPLOY_DIR / "bootstrap.sh").read_text()

    assert '"$(uname -m)" != "aarch64"' in bootstrap
    assert 'NODE_VERSION="22.18.0"' in bootstrap
    assert "sha256sum --check --strict" in bootstrap
    assert 'npm --prefix "$PROJECT_ROOT/watermark"' in bootstrap
    assert "exec -- remotion browser ensure" in bootstrap
    assert "tesseract-ocr" in bootstrap
    assert "ollama pull qwen2.5:7b" in bootstrap
    assert "ollama pull qwen2.5vl:3b" in bootstrap
    assert 'SWAP_SIZE_GB="8"' in bootstrap


def test_bootstrap_builds_the_venv_on_python_311() -> None:
    bootstrap = (DEPLOY_DIR / "bootstrap.sh").read_text()

    assert 'PYTHON_VERSION="3.11"' in bootstrap
    assert "ppa:deadsnakes/ppa" in bootstrap
    assert '"python${PYTHON_VERSION}" -m venv' in bootstrap
    assert "python3 -m venv" not in bootstrap
    # An existing venv on another interpreter is refused, not reused.
    assert 'if [[ "$existing_version" != "$PYTHON_VERSION" ]]' in bootstrap


def test_bootstrap_installs_impersonation_only_when_asked() -> None:
    bootstrap = (DEPLOY_DIR / "bootstrap.sh").read_text()

    assert "WITH_IMPERSONATION=false" in bootstrap
    install = bootstrap.index("requirements-impersonation.txt\"")
    guard = bootstrap.rindex('if [[ "$WITH_IMPERSONATION" == true ]]', 0, install)
    assert guard < install
    assert "PULL_MODELS=true" in bootstrap


def test_impersonation_requirements_are_pinned_and_kept_separate() -> None:
    optional = (PROJECT_ROOT / "requirements-impersonation.txt").read_text()
    runtime = (PROJECT_ROOT / "requirements.txt").read_text()
    pins = [
        line.strip()
        for line in optional.splitlines()
        if line.strip() and not line.startswith("#")
    ]

    assert pins and all("==" in pin for pin in pins)
    assert any(pin.startswith("curl-cffi==") for pin in pins)
    assert "curl" not in runtime.casefold()
    # The pins are yt-dlp's own extra for the yt-dlp version in requirements.txt.
    ytdlp_pin = next(line for line in runtime.splitlines() if line.startswith("yt-dlp=="))
    assert ytdlp_pin.split("==", 1)[1] in optional


def test_verify_script_is_read_only_and_contacts_tiktok_only_with_a_url() -> None:
    verify = (DEPLOY_DIR / "verify.sh").read_text()

    for forbidden in ("pip install", "apt-get", "ollama pull", "rm -"):
        assert forbidden not in verify
    # Reading unit state is allowed; changing it is not.
    import re

    for verb in re.findall(r"systemctl\s+(?:--\S+\s+)*(\S+)", verify):
        assert verb in {"cat", "is-active"}, verb
    assert 'if [[ -n "$PROBE_URL" ]]; then' in verify
    assert "--simulate" in verify
    assert "--preflight-only" in verify
    assert "manage_publisher_host.py status" in verify


def test_verify_script_never_lets_preflight_claim_the_record() -> None:
    verify = (DEPLOY_DIR / "verify.sh").read_text()

    guard = verify.index("if host_is_publisher")
    assert guard < verify.index('check "production route preflight" preflight_passes')


def test_bootstrap_checks_the_platform_before_anything_else() -> None:
    """Run on the laptop, nothing may happen before the refusal."""

    bootstrap = (DEPLOY_DIR / "bootstrap.sh").read_text()
    check = bootstrap.index('if [[ "$(uname -s)" != "Linux"')

    for later in ("SERVICE_USER=", "id -u", "getent", "apt-get", "-m venv"):
        assert check < bootstrap.index(later), later


def test_bootstrap_refuses_on_a_non_linux_host() -> None:
    import platform

    if platform.system() == "Linux" and platform.machine() == "aarch64":
        return
    result = subprocess.run(
        ["bash", str(DEPLOY_DIR / "bootstrap.sh")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert "Oracle VM" in result.stderr


def test_digest_timer_follows_the_tennis_digest_and_sends() -> None:
    service = (DEPLOY_DIR / "sixstar-weekly-digest.service.in").read_text()
    timer = (DEPLOY_DIR / "sixstar-weekly-digest.timer").read_text()

    assert "Type=oneshot" in service
    assert "digest_worker.py --send" in service
    assert "User=@@SERVICE_USER@@" in service
    assert "UMask=0077" in service
    assert "TOKEN=" not in service
    # Fifteen minutes after the tennis digest, so the two never run at once.
    assert "OnCalendar=Mon *-*-* 09:15:00 America/Toronto" in timer
    assert "Persistent=true" in timer


def test_digest_installer_never_enables_and_requires_the_publisher() -> None:
    installer = (DEPLOY_DIR / "install-digest-timer.sh").read_text()
    commands = [
        line.strip()
        for line in installer.splitlines()
        if line.strip() and not line.strip().startswith(("#", "printf"))
    ]

    assert not any("systemctl enable" in line for line in commands)
    assert not any("systemctl start" in line for line in commands)
    assert "manage_publisher_host.py\" status" in installer
    assert "this_machine_publishes" in installer


def test_backup_timer_runs_outside_the_posting_window_and_never_catches_up() -> None:
    timer = (DEPLOY_DIR / "sixstar-state-backup.timer").read_text()

    # Before the 14:00 Six Star window and an hour before the tennis backup.
    assert "OnCalendar=*-*-* 12:30:00 America/Toronto" in timer
    # A catch-up run after a reboot could land inside the window.
    assert "Persistent=false" in timer
    assert "Persistent=true" not in timer


def test_backup_service_creates_then_prunes_with_a_key_outside_the_project() -> None:
    service = (DEPLOY_DIR / "sixstar-state-backup.service.in").read_text()
    starts = [line for line in service.splitlines() if line.startswith("ExecStart=")]

    assert len(starts) == 2
    assert "backup_private_state.py create" in starts[0]
    assert "backup_private_state.py prune" in starts[1]
    assert "--apply" in starts[1]
    assert all("--key-file @@KEY_FILE@@" in line for line in starts)
    # A missing key must fail the unit, not skip it silently.
    assert "ConditionPathExists" not in service
    assert "Nice=19" in service


def test_backup_installer_never_enables_and_guards_the_key() -> None:
    installer = (DEPLOY_DIR / "install-backup-timer.sh").read_text()

    assert "systemctl enable" not in installer.replace(
        "printf '  sudo systemctl enable", ""
    )
    assert "this_machine_publishes" in installer
    assert "must not live inside the project tree" in installer
    assert '"$key_mode" != "600"' in installer


def test_backup_pull_runs_only_on_the_laptop_and_verifies() -> None:
    script = (DEPLOY_DIR / "pull-backups.sh").read_text()

    assert '"$(uname -s)" != "Darwin"' in script
    assert "backup_private_state.py" in script and "verify" in script


def test_performance_review_timer_runs_before_the_digest_and_is_never_enabled() -> None:
    service = (DEPLOY_DIR / "sixstar-performance-review.service.in").read_text()
    timer = (DEPLOY_DIR / "sixstar-performance-review.timer").read_text()
    installer = (DEPLOY_DIR / "install-performance-review-timer.sh").read_text()
    commands = [
        line.strip()
        for line in installer.splitlines()
        if line.strip() and not line.strip().startswith(("#", "printf"))
    ]

    assert "performance_review_worker.py" in service
    assert "LoadCredentialEncrypted=anthropic_api_key:" in service
    assert "UMask=0077" in service
    # The Six Star digest sends Monday 09:15 and must find the review stored.
    assert "OnCalendar=Mon *-*-* 08:45:00 America/Toronto" in timer
    assert not any("systemctl enable" in line for line in commands)
    assert not any("systemctl start" in line for line in commands)
    assert "root:root 600" in installer
    assert "this_machine_publishes" in installer


def test_sixstar_timer_installers_never_overwrite_the_tennis_units() -> None:
    for name in ("digest", "performance-review", "backup"):
        installer = (DEPLOY_DIR / f"install-{name}-timer.sh").read_text()
        assert 'SERVICE_NAME="sixstar-' in installer
        assert 'TIMER_NAME="sixstar-' in installer
        assert "alcaraz-weekly-digest" not in installer
        assert "alcaraz-performance-review" not in installer
        assert "alcaraz-state-backup" not in installer
    assert not list(DEPLOY_DIR.glob("alcaraz-*"))
