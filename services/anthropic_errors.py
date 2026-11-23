"""Errors from Claude calls, importable without the Anthropic SDK installed."""

from __future__ import annotations

from services.anthropic_key import redact_anthropic_keys


class AnthropicCallFailed(RuntimeError):
    """One Claude attempt produced no usable structured result.

    ``reason`` is a stable code: ``max_tokens``, ``refusal``, ``invalid_output``,
    ``api_error``, ``timeout``, ``key_unavailable``, ``insecure_environment`` or
    ``stop_<reason>``. ``category`` carries a refusal's ``stop_details`` category.
    """

    def __init__(
        self,
        reason: str,
        detail: str = "",
        *,
        category: str | None = None,
        raw_output: str | None = None,
    ) -> None:
        self.reason = reason
        self.category = category
        self.raw_output = raw_output
        message = f"Claude call failed: {reason}"
        if category:
            message += f" ({category})"
        if detail:
            message += f": {redact_anthropic_keys(detail)[:500]}"
        super().__init__(message)
