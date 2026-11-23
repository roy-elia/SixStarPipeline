"""The VM unit renders from the configured providers. No systemd needed."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from config import Settings
from services.systemd_unit import (
    CREDENTIAL_DIRECTIVE,
    render_pipeline_unit,
    service_environment,
    unit_needs,
)

REPO = Path(__file__).resolve().parents[1]
TEMPLATE = (REPO / "deploy" / "oracle-free" / "alcaraz-attack-pipeline.service.in").read_text()


def _render(**providers) -> str:
    settings = Settings(_env_file=None, **providers)
    return render_pipeline_unit(
        TEMPLATE,
        unit_needs(settings),
        project_root="/home/ubuntu/AlcarazAttackPipeline",
        user="ubuntu",
        group="ubuntu",
        home="/home/ubuntu",
    )


def _directives(unit: str) -> list[str]:
    return [line for line in unit.splitlines() if line and not line.startswith("#")]


OLLAMA_ONLY = dict(llm_provider="ollama", source_analysis_enabled=True, source_vision_enabled=True)


def test_ollama_configuration_renders_todays_unit() -> None:
    unit = _render(**OLLAMA_ONLY)
    directives = _directives(unit)
    assert "After=network-online.target ollama.service" in directives
    assert "Requires=ollama.service" in directives
    assert 'Environment="SOURCE_VISION_TIMEOUT_SECONDS=900"' in directives
    assert 'Environment="SOURCE_VISION_CANDIDATE_LIMIT=2"' in directives
    assert 'Environment="HOME=/home/ubuntu"' in directives
    assert (
        'Environment="PATH=/home/ubuntu/AlcarazAttackPipeline/.venv/bin:/usr/local/bin:/usr/bin:/bin"'
        in directives
    )
    assert 'Environment="TMPDIR=/var/tmp/alcaraz-attack-pipeline"' in directives
    assert "User=ubuntu" in directives and "WorkingDirectory=/home/ubuntu/AlcarazAttackPipeline" in directives
    assert not any("LoadCredential" in line for line in directives)
    assert "@@" not in unit


def test_default_provider_still_requires_ollama() -> None:
    # The Settings default names openai; the VM unit has always required Ollama.
    directives = _directives(_render())
    assert "Requires=ollama.service" in directives


def test_full_claude_configuration_drops_ollama_and_loads_the_credential() -> None:
    directives = _directives(
        _render(
            llm_provider="anthropic",
            source_vision_provider="anthropic",
            source_analysis_enabled=True,
            source_vision_enabled=True,
        )
    )
    assert "After=network-online.target" in directives
    assert not any("ollama" in line for line in directives)
    assert not any("SOURCE_VISION_TIMEOUT_SECONDS" in line for line in directives)
    assert not any("SOURCE_VISION_CANDIDATE_LIMIT" in line for line in directives)
    assert CREDENTIAL_DIRECTIVE in directives
    assert CREDENTIAL_DIRECTIVE == (
        "LoadCredentialEncrypted=anthropic_api_key:/etc/credstore.encrypted/anthropic_api_key"
    )


def test_claude_text_with_ollama_vision_keeps_ollama_and_its_pins() -> None:
    directives = _directives(_render(
        llm_provider="anthropic",
        mock_strategist=False,
        mock_optimizer=False,
        source_analysis_enabled=True,
        source_vision_enabled=True,
    ))
    assert "Requires=ollama.service" in directives
    assert 'Environment="SOURCE_VISION_TIMEOUT_SECONDS=900"' in directives
    assert CREDENTIAL_DIRECTIVE in directives


def test_claude_vision_with_ollama_text_keeps_ollama_without_vision_pins() -> None:
    directives = _directives(_render(
        llm_provider="ollama",
        source_vision_provider="anthropic",
        source_analysis_enabled=True,
        source_vision_enabled=True,
    ))
    assert "Requires=ollama.service" in directives
    assert not any("SOURCE_VISION_TIMEOUT_SECONDS" in line for line in directives)
    assert CREDENTIAL_DIRECTIVE in directives


def test_claude_text_with_vision_off_needs_no_ollama() -> None:
    live = unit_needs(Settings(
        _env_file=None, llm_provider="anthropic", mock_strategist=False, mock_optimizer=False
    ))
    assert live.ollama is False and live.anthropic is True
    # Mocked text makes no Claude call, so no credential is loaded.
    mocked = unit_needs(Settings(_env_file=None, mock_mode=True, llm_provider="anthropic"))
    assert mocked.anthropic is False


def test_environment_values_cannot_inject_directives() -> None:
    needs = unit_needs(Settings(_env_file=None))
    with pytest.raises(ValueError):
        service_environment(needs, project_root="/home/x y", home="/home/x")
    with pytest.raises(ValueError):
        render_pipeline_unit(TEMPLATE, needs, project_root="/p", user="u\nExecStart=/bin/sh", group="g", home="/h")


def test_render_cli_prints_needs_and_environment(tmp_path) -> None:
    script = REPO / "deploy" / "oracle-free" / "render_unit.py"
    env_file = tmp_path / ".env"
    env_file.write_text("LLM_PROVIDER=ollama\n")
    result = subprocess.run(
        [sys.executable, str(script), "environment", "--home", "/home/ubuntu"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    lines = result.stdout.splitlines()
    assert "HOME=/home/ubuntu" in lines
    assert "SOURCE_VISION_TIMEOUT_SECONDS=900" in lines
    needs = subprocess.run(
        [sys.executable, str(script), "needs"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert '"anthropic": false' in needs.stdout


def test_hardening_drop_in_keeps_the_project_writable() -> None:
    conf = (REPO / "deploy" / "oracle-free" / "alcaraz-attack-pipeline.hardening.conf").read_text()
    directives = [line for line in conf.splitlines() if line and not line.startswith("#")]
    assert directives[0] == "[Service]"
    assert "ProtectSystem=full" in directives
    for unsafe in ("ProtectHome", "PrivateTmp", "MemoryDenyWriteExecute", "ProtectSystem=strict"):
        assert not any(line.startswith(unsafe) for line in directives)
