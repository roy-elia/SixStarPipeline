"""Claude adapter tests. Every client here is a fake; nothing reaches the network."""

from __future__ import annotations

import json
import logging
import os
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
import pytest
from pydantic import BaseModel, SecretStr

from config import Settings
from services import anthropic_llm
from services.anthropic_errors import AnthropicCallFailed
from services.anthropic_llm import AnthropicStructuredLLM, call_claude_structured
from services.api_spend import ApiBudgetExhausted, ledger_from_settings
from services.audit import AuditService
from services.llm import create_structured_llm

FAKE_KEY = "sk-ant-api03-" + "Zx9" * 30 + "-TESTONLYAA"


class Hook(BaseModel):
    hook_text: str


class FakeKeyBackend:
    def __init__(self, key: str | None = FAKE_KEY) -> None:
        self.key = key
        self.reads = 0

    def read(self) -> SecretStr | None:
        self.reads += 1
        return SecretStr(self.key) if self.key else None

    def delete(self) -> bool:
        return True


def _response(
    text: str = '{"hook_text": "Alcaraz drop shot"}',
    *,
    stop_reason: str = "end_turn",
    usage: dict[str, int] | None = None,
    stop_details: Any = None,
    thinking_first: bool = True,
) -> SimpleNamespace:
    content = []
    if thinking_first:
        content.append(SimpleNamespace(type="thinking", thinking="", signature="sig"))
    content.append(SimpleNamespace(type="text", text=text))
    return SimpleNamespace(
        content=content,
        stop_reason=stop_reason,
        stop_details=stop_details,
        usage=usage or {"input_tokens": 1200, "output_tokens": 300},
    )


class FakeClient:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.calls: list[dict[str, Any]] = []
        self.closed = False
        self.messages = self

    async def create(self, **params: Any) -> Any:
        self.calls.append(params)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome

    async def close(self) -> None:
        self.closed = True


class Factory:
    def __init__(self, outcome: Any) -> None:
        self.client = FakeClient(outcome)
        self.keys: list[SecretStr] = []

    def __call__(self, api_key: SecretStr, settings: Settings) -> FakeClient:
        self.keys.append(api_key)
        return self.client


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        llm_provider="anthropic",
        anthropic_spend_ledger_path=tmp_path / "runs" / "api_spend.sqlite",
    )


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    # Claude Code's own shell exports this; the adapter must ignore it.
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://example.invalid")


def _llm(settings: Settings, factory: Factory, **kwargs: Any) -> AnthropicStructuredLLM:
    return AnthropicStructuredLLM(
        Hook,
        settings=settings,
        key_backend=FakeKeyBackend(),
        client_factory=factory,
        threshold_sender=lambda *_: None,
        **kwargs,
    )


MESSAGES = [("system", "Write hooks."), ("human", "Source: rally")]


@pytest.mark.asyncio
async def test_request_shape_follows_the_api_rules(settings: Settings) -> None:
    factory = Factory(_response())
    result = await _llm(settings, factory).ainvoke(MESSAGES)

    assert result == Hook(hook_text="Alcaraz drop shot")
    params = factory.client.calls[0]
    for forbidden in ("temperature", "top_p", "top_k", "tool_choice", "tools"):
        assert forbidden not in params
    assert params["model"] == "claude-sonnet-5-5"
    assert params["max_tokens"] == 8000
    assert params["output_config"]["effort"] == "low"
    assert params["output_config"]["format"]["type"] == "json_schema"
    assert params["output_config"]["format"]["schema"]["properties"]["hook_text"]["type"] == "string"
    assert params["messages"][-1]["role"] == "user"
    assert all(message["role"] == "user" for message in params["messages"])
    assert params["system"] == [
        {"type": "text", "text": "Write hooks.", "cache_control": {"type": "ephemeral"}}
    ]
    assert "Return a single JSON object" not in json.dumps(params)
    assert factory.client.closed


@pytest.mark.asyncio
async def test_api_key_is_passed_explicitly_and_never_stored(
    settings: Settings, tmp_path: Path
) -> None:
    factory = Factory(_response())
    await _llm(settings, factory).ainvoke(MESSAGES)

    assert factory.keys == [SecretStr(FAKE_KEY)]
    assert FAKE_KEY not in repr(factory.keys)
    assert FAKE_KEY not in json.dumps(factory.client.calls, default=str)
    assert all(FAKE_KEY not in value for value in os.environ.values())
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert FAKE_KEY.encode() not in path.read_bytes()


def test_default_client_factory_pins_host_and_disables_retries(settings: Settings) -> None:
    client = anthropic_llm.default_client_factory(SecretStr(FAKE_KEY), settings)
    assert str(client.base_url).rstrip("/") == "https://api.anthropic.com"
    assert client.max_retries == 0
    assert client.timeout == settings.anthropic_request_timeout_seconds


@pytest.mark.asyncio
async def test_repair_retry_runs_at_high_effort(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    llm = create_structured_llm(Hook, settings=settings, repair=True)
    assert isinstance(llm, AnthropicStructuredLLM)
    assert llm.effort == "high"
    assert create_structured_llm(Hook, settings=settings).effort == "low"


@pytest.mark.asyncio
async def test_settles_from_usage(settings: Settings) -> None:
    factory = Factory(
        _response(
            usage={
                "input_tokens": 1000,
                "output_tokens": 200,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0,
            }
        )
    )
    llm = _llm(settings, factory)
    await llm.ainvoke(MESSAGES)
    status = ledger_from_settings(settings).status()
    assert status.settled_usd == Decimal("0.004")
    assert status.reserved_usd == 0
    assert llm.last_result is not None and llm.last_result.cost_usd == Decimal("0.004")


@pytest.mark.asyncio
async def test_max_tokens_is_a_failed_attempt_even_with_valid_json(settings: Settings) -> None:
    factory = Factory(_response(stop_reason="max_tokens"))
    with pytest.raises(AnthropicCallFailed) as failure:
        await _llm(settings, factory).ainvoke(MESSAGES)
    assert failure.value.reason == "max_tokens"
    assert ledger_from_settings(settings).status().settled_usd > 0


@pytest.mark.asyncio
async def test_refusal_records_its_category(settings: Settings) -> None:
    factory = Factory(
        _response(
            text="",
            stop_reason="refusal",
            stop_details=SimpleNamespace(type="refusal", category="general_harms"),
        )
    )
    with pytest.raises(AnthropicCallFailed) as failure:
        await _llm(settings, factory).ainvoke(MESSAGES)
    assert failure.value.reason == "refusal"
    assert failure.value.category == "general_harms"


@pytest.mark.asyncio
async def test_schema_violation_is_a_failed_attempt(settings: Settings) -> None:
    factory = Factory(_response(text='{"hook": 3}'))
    with pytest.raises(AnthropicCallFailed) as failure:
        await _llm(settings, factory).ainvoke(MESSAGES)
    assert failure.value.reason == "invalid_output"


def _request() -> httpx2.Request:
    return httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


@pytest.mark.parametrize(
    ("error", "expected_settled"),
    [
        (lambda: anthropic.APITimeoutError(request=_request()), "full"),
        (lambda: anthropic.APIConnectionError(request=_request()), "full"),
        (
            lambda: anthropic.APIStatusError(
                "server", response=httpx2.Response(500, request=_request()), body=None
            ),
            "full",
        ),
        (
            lambda: anthropic.APIStatusError(
                "bad request", response=httpx2.Response(400, request=_request()), body=None
            ),
            "zero",
        ),
    ],
)
@pytest.mark.asyncio
async def test_unknown_outcomes_settle_at_full_reservation(
    settings: Settings, error, expected_settled: str
) -> None:
    factory = Factory(error())
    with pytest.raises(AnthropicCallFailed):
        await _llm(settings, factory).ainvoke(MESSAGES)
    status = ledger_from_settings(settings).status()
    assert status.reserved_usd == 0
    if expected_settled == "full":
        # 8000 output tokens at $10/M alone is $0.08.
        assert status.settled_usd > Decimal("0.08")
    else:
        assert status.settled_usd == 0


@pytest.mark.asyncio
async def test_cancellation_settles_at_full_reservation(settings: Settings) -> None:
    import asyncio

    factory = Factory(asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await _llm(settings, factory).ainvoke(MESSAGES)
    assert ledger_from_settings(settings).status().settled_usd > Decimal("0.08")


@pytest.mark.asyncio
async def test_sdk_error_text_is_redacted(settings: Settings, caplog) -> None:
    leak = anthropic.APIStatusError(
        f"invalid x-api-key {FAKE_KEY}",
        response=httpx2.Response(401, request=_request()),
        body={"error": {"message": f"key {FAKE_KEY} rejected"}},
    )
    factory = Factory(leak)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(AnthropicCallFailed) as failure:
            await _llm(settings, factory).ainvoke(MESSAGES)
    assert FAKE_KEY not in str(failure.value)
    assert "[redacted-anthropic-key]" in str(failure.value)
    assert failure.value.__cause__ is None
    assert failure.value.__suppress_context__
    assert FAKE_KEY not in caplog.text
    logging.getLogger(__name__).error("upstream said: %s", failure.value)
    assert FAKE_KEY not in caplog.text


def test_audit_redactor_strips_anthropic_keys() -> None:
    assert FAKE_KEY not in AuditService._redact_string(f"error: {FAKE_KEY} was refused")


@pytest.mark.asyncio
async def test_sdk_and_http_debug_logging_stay_off(settings: Settings) -> None:
    for name in ("anthropic", "httpx", "httpx2"):
        logging.getLogger(name).setLevel(logging.DEBUG)
    await _llm(settings, Factory(_response())).ainvoke(MESSAGES)
    for name in ("anthropic", "httpx", "httpx2"):
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING


@pytest.mark.asyncio
async def test_credential_environment_variables_block_the_call(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "not-a-real-token")
    factory = Factory(_response())
    with pytest.raises(AnthropicCallFailed) as failure:
        await _llm(settings, factory).ainvoke(MESSAGES)
    assert failure.value.reason == "insecure_environment"
    assert factory.client.calls == []


@pytest.mark.asyncio
async def test_missing_key_blocks_before_reserving(settings: Settings) -> None:
    factory = Factory(_response())
    llm = AnthropicStructuredLLM(
        Hook, settings=settings, key_backend=FakeKeyBackend(None), client_factory=factory
    )
    with pytest.raises(AnthropicCallFailed) as failure:
        await llm.ainvoke(MESSAGES)
    assert failure.value.reason == "key_unavailable"
    assert factory.client.calls == []
    assert not settings.anthropic_spend_ledger_path.exists()


@pytest.mark.asyncio
async def test_exhausted_budget_never_sends(settings: Settings) -> None:
    tight = settings.model_copy(
        update={
            "anthropic_run_budget_usd": Decimal("0.01"),
            "anthropic_daily_budget_usd": Decimal("0.01"),
        }
    )
    factory = Factory(_response())
    with pytest.raises(ApiBudgetExhausted):
        await _llm(tight, factory).ainvoke(MESSAGES)
    assert factory.client.calls == []


@pytest.mark.asyncio
async def test_threshold_alerts_go_to_the_sender(settings: Settings) -> None:
    small = settings.model_copy(
        update={
            "anthropic_monthly_budget_usd": Decimal("0.20"),
            "anthropic_daily_budget_usd": Decimal("0.20"),
            "anthropic_run_budget_usd": Decimal("0.20"),
        }
    )
    sent: list[int] = []
    llm = AnthropicStructuredLLM(
        Hook,
        settings=small,
        key_backend=FakeKeyBackend(),
        client_factory=Factory(
            _response(usage={"input_tokens": 0, "output_tokens": 19_000})
        ),
        threshold_sender=lambda threshold, _settings: sent.append(threshold),
    )
    small = small.model_copy(update={"anthropic_text_max_tokens": 1000})
    llm.settings = small
    await llm.ainvoke(MESSAGES)
    assert sent == [50, 80, 95]


@pytest.mark.asyncio
async def test_vision_style_call_counts_images(settings: Settings) -> None:
    factory = Factory(_response())
    result = await call_claude_structured(
        settings=settings,
        model="claude-haiku-5-5",
        effort="low",
        max_tokens=2000,
        system=None,
        user_content=[
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": "AAAA"}},
            {"type": "text", "text": "Assess."},
        ],
        schema=Hook,
        purpose="vision",
        key_backend=FakeKeyBackend(),
        client_factory=factory,
        threshold_sender=lambda *_: None,
    )
    assert result.parsed == {"hook_text": "Alcaraz drop shot"}
    assert "system" not in factory.client.calls[0]
    assert factory.client.calls[0]["output_config"]["effort"] == "low"


@pytest.mark.asyncio
async def test_default_threshold_alert_uses_the_grouped_telegram_path(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from services import telegram

    events: list[Any] = []

    async def fake_grouped(event, *, settings):  # noqa: ANN001
        events.append(event)

    monkeypatch.setattr(telegram, "send_grouped_event_alert", fake_grouped)
    await anthropic_llm.default_threshold_sender(80, settings)
    assert len(events) == 1
    assert "80%" in events[0].title
    assert events[0].next_step == "manage_api_spend.py status"
