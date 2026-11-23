"""Zero-side-effect end-to-end pipeline simulation, optionally using local Ollama."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import tempfile
from pathlib import Path
from uuid import uuid4


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run an isolated no-cost pipeline simulation.")
    parser.add_argument(
        "--local-llm",
        action="store_true",
        help="Use the configured local Ollama model for strategist and optimizer.",
    )
    return parser.parse_args()


async def main() -> None:
    args = parse_args()
    with tempfile.TemporaryDirectory(prefix="alcaraz-pipeline-simulation-") as temp_dir:
        # macOS exposes its temporary directory through /var -> /private/var.
        # Canonicalize the trusted, freshly-created root before secure storage
        # rejects symlinked path components.
        _force_isolated_mock_environment(
            Path(temp_dir).resolve(),
            local_llm=args.local_llm,
        )

        from langgraph.types import Command

        from config import get_settings
        from graph import build_graph
        from models import PipelineStage, PipelineState, Platform

        get_settings.cache_clear()
        app = build_graph()
        config = {"configurable": {"thread_id": f"simulation-{uuid4().hex}"}}
        initial_state = PipelineState(
            source_platform=Platform.YOUTUBE_SHORTS,
            destination_platform=Platform.TIKTOK,
            target_accounts=["example_creator_i"],
        )
        interrupted = await app.ainvoke(initial_state.model_dump(mode="json"), config=config)
        interrupt_payload = _approval_interrupt_payload(interrupted)
        result = await app.ainvoke(
            Command(
                resume={
                    "approved": True,
                    "content_sha256": interrupt_payload["content_sha256"],
                    "approval_sha256": interrupt_payload["approval_sha256"],
                }
            ),
            config=config,
        )
        if result.get("current_stage") != PipelineStage.PUBLISHED:
            raise RuntimeError("isolated simulation did not reach the published stage")
        print(
            json.dumps(
                {
                    "current_stage": str(result["current_stage"]),
                    "published_platforms": [
                        getattr(platform, "value", str(platform))
                        for platform in result.get("publication_results", {})
                    ],
                    "local_llm": args.local_llm,
                },
                indent=2,
            )
        )


def _force_isolated_mock_environment(root: Path, *, local_llm: bool) -> None:
    os.environ.update(
        {
            "AUDIT_ENABLED": "false",
            "ENVIRONMENT": "development",
            "LANGGRAPH_STRICT_MSGPACK": "true",
            "MOCK_MODE": "true",
            "MOCK_SCRAPER": "true",
            "MOCK_STRATEGIST": "false" if local_llm else "true",
            "MOCK_RENDERER": "true",
            "MOCK_TELEGRAM": "true",
            "MOCK_OPTIMIZER": "false" if local_llm else "true",
            "MOCK_PUBLISHER": "true",
            # Production holds very recent sources for a later cycle. The mock
            # fixture is intentionally timeless, so that moving calendar must
            # not turn an end-to-end simulator into a no-candidate run.
            "SOURCE_MIN_AGE_DAYS": "0",
            "PUBLISH_LEDGER_PATH": str(root / "publish-ledger.sqlite"),
            "RENDER_OUTPUT_DIR": str(root / "runs"),
            "SCRAPER_CACHE_DIR": str(root / "scraper-cache"),
            "SOURCE_CACHE_DIR": str(root / "source-cache"),
            "TELEGRAM_NOTIFICATION_STATE_PATH": str(
                root / "telegram-notifications.sqlite"
            ),
            "TELEGRAM_POLL_LOCK_PATH": str(root / "telegram.lock"),
        }
    )


def _approval_interrupt_payload(result: dict[str, object]) -> dict[str, object]:
    interrupts = result.get("__interrupt__")
    if not isinstance(interrupts, (list, tuple)) or not interrupts:
        logs = result.get("logs")
        last_log = logs[-1] if isinstance(logs, list) and logs else "no diagnostic log"
        raise RuntimeError(
            "isolated simulation stopped before approval at "
            f"{result.get('current_stage', 'unknown')}: {last_log}"
        )
    payload = getattr(interrupts[0], "value", None)
    if not isinstance(payload, dict):
        raise RuntimeError("isolated simulation returned an invalid approval payload")
    return payload


if __name__ == "__main__":
    asyncio.run(main())
