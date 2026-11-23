"""LLM provider factory tests."""

from __future__ import annotations

import pytest

import services.llm as llm_module
from config import Settings
from models import OptimizedMetadata


def test_create_chat_model_selects_ollama(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ollama provider should build a local ChatOllama client."""

    calls: dict[str, object] = {}

    class FakeChatOllama:
        def __init__(self, **kwargs: object) -> None:
            calls.update(kwargs)

    monkeypatch.setattr(llm_module, "ChatOllama", FakeChatOllama)

    model = llm_module.create_chat_model(
        Settings(llm_provider="ollama", ollama_model="qwen2.5:7b", _env_file=None)
    )

    assert isinstance(model, FakeChatOllama)
    assert calls["model"] == "qwen2.5:7b"
    assert calls["base_url"] == "http://localhost:11434"
    assert calls["temperature"] == 0.2
    assert calls["client_kwargs"] == {"timeout": 300.0}


def test_create_chat_model_requires_openai_key() -> None:
    """OpenAI provider should fail fast without credentials."""

    with pytest.raises(ValueError, match="OPENAI_API_KEY is required"):
        llm_module.create_chat_model(
            Settings(llm_provider="openai", openai_api_key=None, _env_file=None)
        )


def test_create_structured_llm_uses_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """Structured factory should delegate to LangChain's schema binding."""

    class FakeChatModel:
        def with_structured_output(
            self,
            schema: object,
            **kwargs: object,
        ) -> tuple[str, object, dict[str, object]]:
            return ("structured", schema, kwargs)

    monkeypatch.setattr(
        llm_module,
        "create_chat_model",
        lambda settings=None: FakeChatModel(),
    )

    structured = llm_module.create_structured_llm(
        OptimizedMetadata,
        settings=Settings(llm_provider="ollama", _env_file=None),
    )

    assert structured == ("structured", OptimizedMetadata, {"method": "json_mode"})


def test_structured_output_instructions_include_schema_name() -> None:
    """Local JSON-mode prompts should include the target schema."""

    instructions = llm_module.structured_output_instructions(OptimizedMetadata)

    assert "OptimizedMetadata" in instructions
    assert "JSON object" in instructions
