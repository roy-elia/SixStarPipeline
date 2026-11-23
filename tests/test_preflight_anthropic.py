"""Preflight for the Claude provider. Key stores and HTTP are faked."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr

from config import Settings
from services.api_spend import RequestEstimate, ledger_from_settings
from services.preflight import PreflightService
from test_preflight import _state

FAKE_KEY = "sk-ant-api03-" + "Q" * 60 + "-TESTONLY"


class FakeKeyBackend:
    def __init__(self, key: str | None) -> None:
        self.key = key

    def read(self) -> SecretStr | None:
        return SecretStr(self.key) if self.key else None

    def delete(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def _no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)


def _anthropic_settings(tmp_path, **updates) -> Settings:
    return Settings(
        mock_mode=True,
        mock_strategist=False,
        llm_provider="anthropic",
        anthropic_spend_ledger_path=tmp_path / "runs" / "api_spend.sqlite",
        _env_file=None,
        **updates,
    )


def _no_http(request: httpx.Request) -> httpx.Response:
    raise AssertionError(f"unexpected request to {request.url}")


async def _validate(settings: Settings, tmp_path, key: str | None = FAKE_KEY, handler=_no_http):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        async with PreflightService(
            settings=settings,
            client=client,
            anthropic_key_backend=FakeKeyBackend(key),
            env_file=tmp_path / "absent.env",
        ) as preflight:
            return await preflight.validate(_state())
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_anthropic_key_and_headroom_are_checked_without_ollama(tmp_path) -> None:
    checks = await _validate(_anthropic_settings(tmp_path), tmp_path)
    assert "Anthropic API key present in the key store" in checks
    assert any(check.startswith("Claude API budget headroom $1.5") for check in checks)
    assert "anthropic text model available" in checks


@pytest.mark.asyncio
async def test_missing_key_fails_preflight(tmp_path) -> None:
    with pytest.raises(ValueError, match="no Anthropic API key is stored"):
        await _validate(_anthropic_settings(tmp_path), tmp_path, key=None)


@pytest.mark.asyncio
async def test_no_budget_headroom_fails_preflight(tmp_path) -> None:
    settings = _anthropic_settings(tmp_path)
    ledger = ledger_from_settings(settings)
    for index in range(4):
        ledger.reserve(
            RequestEstimate("claude-sonnet-5-5", 1, 1, Decimal("1.00")),
            run_id=f"earlier-{index}",
        )
    # $4 of the $5 day is held; one more run needs $1.50.
    with pytest.raises(ValueError, match="api_budget_exhausted"):
        await _validate(settings, tmp_path)


@pytest.mark.asyncio
async def test_api_key_in_process_environment_fails_even_when_mocked(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    settings = Settings(mock_mode=True, _env_file=None)
    with pytest.raises(ValueError) as failure:
        await _validate(settings, tmp_path)
    assert "ANTHROPIC_API_KEY" in str(failure.value)
    assert FAKE_KEY not in str(failure.value)


@pytest.mark.asyncio
async def test_api_key_in_env_file_fails_without_echoing_it(tmp_path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(f"MOCK_MODE=true\nexport ANTHROPIC_API_KEY={FAKE_KEY}\n")
    settings = Settings(mock_mode=True, _env_file=None)
    client = httpx.AsyncClient(transport=httpx.MockTransport(_no_http))
    with pytest.raises(ValueError) as failure:
        async with PreflightService(
            settings=settings, client=client, env_file=env_file
        ) as preflight:
            await preflight.validate(_state())
    await client.aclose()
    assert "ANTHROPIC_API_KEY" in str(failure.value)
    assert FAKE_KEY not in str(failure.value)


@pytest.mark.asyncio
async def test_vision_provider_selects_which_model_check_runs(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(PreflightService, "_validate_local_renderer", lambda self: None)
    requested: list[str] = []

    def tags(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        return httpx.Response(200, json={"models": [{"name": "qwen2.5:7b"}]})

    common = dict(
        mock_mode=True,
        mock_renderer=False,
        mock_strategist=False,
        llm_provider="ollama",
        ollama_base_url="http://ollama.test:11434",
        source_analysis_enabled=True,
        source_vision_enabled=True,
        anthropic_spend_ledger_path=tmp_path / "runs" / "api_spend.sqlite",
        _env_file=None,
    )
    claude_vision = await _validate(
        Settings(source_vision_provider="anthropic", **common), tmp_path, handler=tags
    )
    # Only the Ollama text model was looked up; the vision model was not.
    assert requested == ["/api/tags"]
    assert "local tennis vision model available" not in claude_vision
    assert "Anthropic API key present in the key store" in claude_vision

    requested.clear()
    with pytest.raises(ValueError, match="qwen2.5vl:3b"):
        await _validate(
            Settings(source_vision_provider="ollama", **common), tmp_path, handler=tags
        )
    assert requested == ["/api/tags", "/api/tags"]


@pytest.mark.asyncio
async def test_linux_preflight_reads_the_systemd_credential_only(tmp_path) -> None:
    from services.anthropic_key import CREDENTIAL_NAME, SystemdCredentialBackend

    directory = tmp_path / "credentials"
    directory.mkdir()
    (directory / CREDENTIAL_NAME).write_text(FAKE_KEY)
    (directory / CREDENTIAL_NAME).chmod(0o400)
    settings = _anthropic_settings(tmp_path)
    client = httpx.AsyncClient(transport=httpx.MockTransport(_no_http))
    async with PreflightService(
        settings=settings,
        client=client,
        anthropic_key_backend=SystemdCredentialBackend(
            {"CREDENTIALS_DIRECTORY": str(directory)}
        ),
        env_file=tmp_path / "absent.env",
    ) as preflight:
        checks = await preflight.validate(_state())
    assert "Anthropic API key present in the key store" in checks

    outside = PreflightService(
        settings=settings,
        client=client,
        anthropic_key_backend=SystemdCredentialBackend({}),
        env_file=tmp_path / "absent.env",
    )
    with pytest.raises(ValueError, match="run-with-anthropic-key.sh"):
        await outside.validate(_state())
    await client.aclose()
