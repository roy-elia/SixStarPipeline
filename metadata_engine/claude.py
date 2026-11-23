"""The engine's one route to Claude: the pipeline's own adapter.

``services.anthropic_llm.call_claude_structured`` reads the key from the
pipeline's key store at call time, reserves the worst-case cost in the shared spend ledger
before sending, settles from ``usage`` afterwards, and fails on refusal or
truncation. The engine adds no key handling and no spend accounting of its own,
so the pipeline's monthly, daily and per-run caps cover every engine call.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from services.anthropic_errors import AnthropicCallFailed
from services.anthropic_llm import call_claude_structured, default_client_factory
from services.api_spend import ApiBudgetExhausted, ApiSpendBlocked


class ClaudeCallFailed(RuntimeError):
    """No usable answer. ``reason`` is a short stable code; ``raw_output`` is
    the model's text when there was one (for a retry)."""

    def __init__(self, reason: str, detail: str = "", *, raw_output: str | None = None) -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.raw_output = raw_output


@dataclass(frozen=True)
class ClaudeReply:
    parsed: dict[str, Any]
    text: str
    usage: dict[str, Any]


def _client_factory(timeout_seconds: float | None):
    if timeout_seconds is None:
        return None

    def factory(api_key: Any, settings: Any) -> Any:
        return default_client_factory(
            api_key,
            settings.model_copy(update={"anthropic_request_timeout_seconds": timeout_seconds}),
        )

    return factory


async def call_engine_claude(
    settings: Any,
    *,
    purpose: str,
    model: str,
    effort: str,
    max_tokens: int,
    system: str,
    user_text: str,
    schema: dict[str, Any],
    cache_system: bool = False,
    timeout_seconds: float | None = None,
) -> ClaudeReply:
    """One structured call through the pipeline's adapter."""

    try:
        result = await call_claude_structured(
            settings=settings,
            model=model,
            effort=effort,  # type: ignore[arg-type]
            max_tokens=max_tokens,
            system=system,
            user_content=[{"type": "text", "text": user_text}],
            schema=schema,
            purpose=purpose,
            cache_system=cache_system,
            client_factory=_client_factory(timeout_seconds),
        )
    except ApiBudgetExhausted as exc:
        raise ClaudeCallFailed("budget_exhausted", str(exc)) from None
    except ApiSpendBlocked as exc:
        raise ClaudeCallFailed("spend_blocked", str(exc)) from None
    except AnthropicCallFailed as exc:
        raise ClaudeCallFailed(exc.reason, str(exc), raw_output=exc.raw_output) from None
    return ClaudeReply(
        parsed=result.parsed,
        text=result.text,
        usage={
            "input_tokens": result.input_tokens,
            "output_tokens": result.output_tokens,
            "cache_creation_input_tokens": result.cache_creation_input_tokens,
            "cache_read_input_tokens": result.cache_read_input_tokens,
            "cost_usd": float(result.cost_usd),
        },
    )
