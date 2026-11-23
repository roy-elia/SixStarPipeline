"""Thin adapter over the official Anthropic SDK for structured Claude calls.

Every request here:

- reserves its worst-case cost in the spend ledger before it is sent, and
  settles from ``usage`` (or at the full reservation when the outcome is
  unknown) afterwards;
- uses native structured outputs (``output_config.format``), never a forced
  ``tool_choice``, and still validates the result with Pydantic;
- sends no ``temperature``/``top_p``/``top_k`` and ends on a user turn;
- reads the key from the Keychain at call time and passes it explicitly to the
  client, with the SDK's own retries off so one request is one reservation.

Errors leave this module with any key-shaped text redacted.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Callable, Generic, Literal, Sequence, TypeVar

import anthropic
from pydantic import BaseModel, SecretStr, ValidationError

from config import Settings, get_settings
from services.anthropic_errors import AnthropicCallFailed
from services.anthropic_key import (
    KeyBackend,
    forbidden_environment_names,
    read_api_key,
)
from services.api_spend import (
    ApiSpendLedger,
    ApiSpendUnavailable,
    CacheTtl,
    RequestEstimate,
    SpendReservation,
    cost_from_usage,
    estimate_request,
    ledger_from_settings,
)

# AnthropicCallFailed is re-exported so callers can catch it from here as well.
__all__ = ["AnthropicCallFailed", "AnthropicStructuredLLM", "call_claude_structured"]

SchemaT = TypeVar("SchemaT", bound=BaseModel)
Effort = Literal["low", "medium", "high", "xhigh", "max"]
API_BASE_URL = "https://api.anthropic.com"
# HTTP statuses that mean the request was rejected before any inference ran.
_UNBILLED_STATUSES = frozenset({400, 401, 403, 404, 413, 422, 429})
_QUIET_LOGGERS = ("anthropic", "anthropic._base_client", "httpx", "httpx2", "httpcore")

ClientFactory = Callable[[SecretStr, Settings], Any]
ThresholdSender = Callable[[int, Settings], Any]


@dataclass(frozen=True)
class ClaudeResult:
    parsed: dict[str, Any]
    text: str
    model: str
    stop_reason: str
    cost_usd: Any
    input_tokens: int
    output_tokens: int
    cache_creation_input_tokens: int
    cache_read_input_tokens: int


def default_client_factory(api_key: SecretStr, settings: Settings) -> Any:
    return anthropic.AsyncAnthropic(
        api_key=api_key.get_secret_value(),
        # Explicit so an ANTHROPIC_BASE_URL in the environment cannot redirect
        # the key to another host.
        base_url=API_BASE_URL,
        max_retries=0,
        timeout=settings.anthropic_request_timeout_seconds,
    )


async def default_threshold_sender(threshold: int, settings: Settings) -> None:
    from services.telegram import send_grouped_event_alert
    from services.telegram_format import NotificationEvent, Severity

    status = None
    try:
        from services.api_spend import read_status

        status = read_status(settings)
    except Exception:  # noqa: BLE001 - the alert matters more than its detail
        status = None
    detail = (
        f"Month-to-date ${status.as_dict()['spent_usd']} spent, "
        f"${status.as_dict()['reserved_usd']} reserved, projected "
        f"${status.as_dict()['projected_month_end_usd']} by month end."
        if status is not None
        else "Spend status unavailable."
    )
    await send_grouped_event_alert(
        NotificationEvent(
            title=f"Claude API spend passed {threshold}% of the monthly budget",
            severity=Severity.WARNING if threshold < 95 else Severity.FAILURE,
            reason=detail,
            next_step="manage_api_spend.py status",
        ),
        settings=settings,
    )


def _quiet_sdk_logging() -> None:
    for name in _QUIET_LOGGERS:
        logger = logging.getLogger(name)
        if logger.getEffectiveLevel() < logging.WARNING:
            logger.setLevel(logging.WARNING)


def estimate_structured_request(
    *,
    model: str,
    max_tokens: int,
    system: str | None,
    user_content: list[dict[str, Any]],
    output_schema: dict[str, Any],
    cache_ttl: CacheTtl | None,
) -> RequestEstimate:
    """The reservation one structured request makes, before it is sent.

    Shared with the vision replay's plan so its stated ceiling is computed the
    same way the ledger reserves.
    """

    schema_text = json.dumps(output_schema, sort_keys=True, separators=(",", ":"))
    texts = [schema_text]
    if system:
        texts.append(system)
    image_count = 0
    for block in user_content:
        if block.get("type") == "text":
            texts.append(str(block.get("text", "")))
        elif block.get("type") == "image":
            image_count += 1
        else:
            raise ValueError(f"unsupported content block {block.get('type')!r}")
    return estimate_request(
        model=model,
        texts=texts,
        image_count=image_count,
        max_output_tokens=max_tokens,
        cache_ttl=cache_ttl,
    )


async def call_claude_structured(
    *,
    settings: Settings,
    model: str,
    effort: Effort,
    max_tokens: int,
    system: str | None,
    user_content: list[dict[str, Any]],
    schema: type[BaseModel] | dict[str, Any],
    purpose: str,
    cache_system: bool = False,
    ledger: ApiSpendLedger | None = None,
    key_backend: KeyBackend | None = None,
    client_factory: ClientFactory | None = None,
    threshold_sender: ThresholdSender | None = None,
) -> ClaudeResult:
    """Send one structured request and return its parsed JSON object.

    Raises ``ApiSpendBlocked`` before sending when spending cannot be bounded,
    and ``AnthropicCallFailed`` when the attempt produced nothing usable.
    """

    _quiet_sdk_logging()
    insecure = forbidden_environment_names()
    if insecure:
        raise AnthropicCallFailed(
            "insecure_environment",
            "credential variables are set in the process environment: "
            + ", ".join(insecure),
        )
    if not user_content:
        raise ValueError("a Claude request must end on a non-empty user turn")
    try:
        api_key = read_api_key(key_backend)
    except Exception as exc:  # noqa: BLE001 - every key failure blocks the call
        raise AnthropicCallFailed("key_unavailable", str(exc)) from None

    output_schema = anthropic.transform_schema(schema)
    cache_ttl: CacheTtl | None = "5m" if cache_system and system else None
    estimate = estimate_structured_request(
        model=model,
        max_tokens=max_tokens,
        system=system,
        user_content=user_content,
        output_schema=output_schema,
        cache_ttl=cache_ttl,
    )
    spend = ledger or ledger_from_settings(settings)
    reservation = spend.reserve(estimate, purpose=purpose)

    params: dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": user_content}],
        "output_config": {
            "effort": effort,
            "format": {"type": "json_schema", "schema": output_schema},
        },
    }
    if system:
        system_block: dict[str, Any] = {"type": "text", "text": system}
        if cache_ttl is not None:
            system_block["cache_control"] = {"type": "ephemeral"}
        params["system"] = [system_block]

    client = (client_factory or default_client_factory)(api_key, settings)
    del api_key
    response = await _send(client, params, spend, reservation)

    try:
        usage_cost = cost_from_usage(model, getattr(response, "usage", None), cache_ttl=cache_ttl)
        settlement = spend.settle(reservation, usage_cost)
    except ApiSpendUnavailable:
        settlement = spend.settle_unknown(reservation, "usage_unreadable")
        usage_cost = None
    await _send_thresholds(settlement.crossed_thresholds, settings, threshold_sender)

    stop_reason = str(getattr(response, "stop_reason", "") or "")
    text = "".join(
        str(getattr(block, "text", "") or "")
        for block in (getattr(response, "content", None) or [])
        if getattr(block, "type", None) == "text"
    )
    if stop_reason == "refusal":
        details = getattr(response, "stop_details", None)
        raise AnthropicCallFailed(
            "refusal", category=getattr(details, "category", None) if details else None
        )
    if stop_reason == "max_tokens":
        # Valid-looking JSON cut at the ceiling is still an incomplete answer.
        raise AnthropicCallFailed("max_tokens", raw_output=text)
    if stop_reason != "end_turn":
        raise AnthropicCallFailed(f"stop_{stop_reason or 'missing'}", raw_output=text)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        raise AnthropicCallFailed("invalid_output", "response was not JSON", raw_output=text) from None
    if not isinstance(parsed, dict):
        raise AnthropicCallFailed("invalid_output", "response was not an object", raw_output=text)
    return ClaudeResult(
        parsed=parsed,
        text=text,
        model=model,
        stop_reason=stop_reason,
        cost_usd=settlement.amount_usd,
        input_tokens=usage_cost.input_tokens if usage_cost else 0,
        output_tokens=usage_cost.output_tokens if usage_cost else 0,
        cache_creation_input_tokens=usage_cost.cache_creation_input_tokens if usage_cost else 0,
        cache_read_input_tokens=usage_cost.cache_read_input_tokens if usage_cost else 0,
    )


async def _send(
    client: Any,
    params: dict[str, Any],
    spend: ApiSpendLedger,
    reservation: SpendReservation,
) -> Any:
    try:
        return await client.messages.create(**params)
    except anthropic.APIStatusError as exc:
        if exc.status_code in _UNBILLED_STATUSES:
            spend.settle(reservation, _zero_usage(reservation.model))
        else:
            spend.settle_unknown(reservation, f"http_{exc.status_code}")
        raise AnthropicCallFailed("api_error", f"HTTP {exc.status_code}: {exc}") from None
    except anthropic.APITimeoutError as exc:
        spend.settle_unknown(reservation, "timeout")
        raise AnthropicCallFailed("timeout", str(exc)) from None
    except anthropic.APIConnectionError as exc:
        spend.settle_unknown(reservation, "connection_error")
        raise AnthropicCallFailed("api_error", str(exc)) from None
    except BaseException as exc:
        # Cancellation, a crash, anything: the request may have been billed.
        spend.settle_unknown(reservation, f"unknown_{type(exc).__name__}")
        if isinstance(exc, Exception):
            raise AnthropicCallFailed("api_error", str(exc)) from None
        raise
    finally:
        close = getattr(client, "close", None)
        if close is not None:
            try:
                await close()
            except Exception:  # noqa: BLE001 - closing never changes the outcome
                pass


def _zero_usage(model: str) -> Any:
    return cost_from_usage(model, {"input_tokens": 0, "output_tokens": 0}, cache_ttl=None)


async def _send_thresholds(
    thresholds: Sequence[int],
    settings: Settings,
    sender: ThresholdSender | None,
) -> None:
    for threshold in thresholds:
        try:
            result = (sender or default_threshold_sender)(threshold, settings)
            if hasattr(result, "__await__"):
                await result
        except Exception:  # noqa: BLE001 - an alert failure never fails the call
            logging.getLogger(__name__).warning(
                "Claude API spend threshold %s%% alert could not be sent", threshold
            )


def _split_messages(messages: Sequence[Any]) -> tuple[str | None, str]:
    """Map LangChain-style ("system"|"human", text) pairs to system and user text.

    Consecutive user texts are joined into the single final user turn, so the
    request always ends on a user turn and never carries an assistant prefill.
    """

    system_parts: list[str] = []
    user_parts: list[str] = []
    for message in messages:
        if isinstance(message, tuple) and len(message) == 2:
            role, content = message
        else:
            role = getattr(message, "type", None) or getattr(message, "role", None)
            content = getattr(message, "content", None)
        if not isinstance(content, str):
            raise ValueError("only text messages are supported on the Claude path")
        if role == "system":
            if user_parts:
                raise ValueError("system text must precede user text")
            system_parts.append(content)
        elif role in {"human", "user"}:
            user_parts.append(content)
        else:
            raise ValueError(f"unsupported message role {role!r} on the Claude path")
    if not user_parts:
        raise ValueError("a Claude request must end on a user turn")
    system = "\n\n".join(system_parts) if system_parts else None
    return system, "\n\n".join(user_parts)


class AnthropicStructuredLLM(Generic[SchemaT]):
    """Drop-in for ``create_structured_llm(...)``: ``await llm.ainvoke(messages)``."""

    def __init__(
        self,
        schema: type[SchemaT],
        *,
        settings: Settings | None = None,
        effort: Effort | None = None,
        purpose: str | None = None,
        ledger: ApiSpendLedger | None = None,
        key_backend: KeyBackend | None = None,
        client_factory: ClientFactory | None = None,
        threshold_sender: ThresholdSender | None = None,
    ) -> None:
        self.schema = schema
        self.settings = settings or get_settings()
        self.effort: Effort = effort or self.settings.anthropic_text_effort
        self.purpose = purpose or schema.__name__
        self.ledger = ledger
        self.key_backend = key_backend
        self.client_factory = client_factory
        self.threshold_sender = threshold_sender
        self.last_result: ClaudeResult | None = None

    async def ainvoke(self, messages: Sequence[Any]) -> SchemaT:
        system, user_text = _split_messages(messages)
        result = await call_claude_structured(
            settings=self.settings,
            model=self.settings.anthropic_text_model,
            effort=self.effort,
            max_tokens=self.settings.anthropic_text_max_tokens,
            system=system,
            user_content=[{"type": "text", "text": user_text}],
            schema=self.schema,
            purpose=self.purpose,
            cache_system=self.settings.anthropic_prompt_cache_enabled,
            ledger=self.ledger,
            key_backend=self.key_backend,
            client_factory=self.client_factory,
            threshold_sender=self.threshold_sender,
        )
        self.last_result = result
        try:
            return self.schema.model_validate(result.parsed)
        except ValidationError as exc:
            raise AnthropicCallFailed(
                "invalid_output", str(exc), raw_output=result.text
            ) from None


def environment_is_clean() -> bool:
    return not forbidden_environment_names(dict(os.environ))
