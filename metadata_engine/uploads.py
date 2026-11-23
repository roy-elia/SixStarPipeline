"""Record which backend wrote each of your Shorts, and link the YouTube video id.

The pipeline calls ``record_from_pipeline`` at the end of the optimizer. The
video id is not captured here: the pipeline already stores it in its publish
ledger (``publish_attempts.publication_id``, written by ``mark_success`` in
``graph.publish_node``), keyed by the same thread and render ids. ``link_uploads``
copies it across whenever ``collect`` or ``report`` runs.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from metadata_engine.store import Store, utc_now

log = logging.getLogger(__name__)

BACKENDS = ("claude", "local", "local_fallback")
# A locked database loses this one row rather than holding up the run. SQLite's
# default would wait 5 seconds.
RECORD_LOCK_TIMEOUT_SECONDS = 0.5


@dataclass(frozen=True)
class PublishedVideo:
    thread_id: str
    render_id: str
    video_id: str


def youtube_title_and_description(metadata: Any) -> tuple[str, str]:
    """The title and description exactly as the publisher sends them.

    ``YouTubeShortsPublisher._ensure_shorts_marker`` reads only its argument, so
    it is called unbound rather than copied; the recorded description then
    cannot drift from the uploaded one, and posting code is left untouched.
    """

    from services.publisher import YouTubeShortsPublisher

    return YouTubeShortsPublisher._ensure_shorts_marker(None, metadata)  # type: ignore[arg-type]


def record_from_pipeline(
    store_path: Any,
    *,
    thread_id: str,
    render_id: str,
    backend: str,
    writer_model: str | None,
    writer_effort: str | None,
    playbook_version: str | None,
    writer_fallback_reason: str | None,
    pipeline_fallback_reason: str | None,
    metadata: Any,
    audience_segment: str | None = None,
    clock: Callable[[], datetime] = utc_now,
) -> bool:
    """Store one row. Never raises: recording must not block a render."""

    try:
        if backend not in BACKENDS:
            raise ValueError(f"unknown backend {backend!r}")
        title, description = youtube_title_and_description(metadata)
        store = Store(store_path, timeout=RECORD_LOCK_TIMEOUT_SECONDS)
        try:
            store.record_upload(
                thread_id=thread_id,
                render_id=render_id,
                backend=backend,
                writer_model=writer_model,
                writer_effort=writer_effort,
                playbook_version=playbook_version,
                writer_fallback_reason=writer_fallback_reason,
                pipeline_fallback_reason=pipeline_fallback_reason,
                audience_segment=audience_segment,
                title=title,
                description=description,
                hashtags=list(metadata.hashtags),
                tags=list(metadata.tags),
                now=clock(),
            )
        finally:
            store.close()
    except Exception as exc:  # noqa: BLE001 - see docstring
        log.warning(
            "metadata engine could not record %s/%s: %s: %s",
            thread_id,
            render_id,
            type(exc).__name__,
            exc,
        )
        return False
    return True


def published_youtube_videos(settings: Any) -> list[PublishedVideo]:
    """Successful YouTube publications from the pipeline's publish ledger."""

    from models import Platform
    from services.publish_ledger import PublishLedger

    rows = PublishLedger(settings=settings).successful_publications(
        destination_platform=Platform.YOUTUBE_SHORTS, limit=5_000
    )
    return [
        PublishedVideo(
            thread_id=row["thread_id"],
            render_id=row["render_id"],
            video_id=str(row["publication_id"]),
        )
        for row in rows
        if row.get("publication_id")
    ]


def link_uploads(
    store: Store,
    published: Iterable[PublishedVideo],
    *,
    clock: Callable[[], datetime] = utc_now,
) -> int:
    """Attach video ids to recorded rows. Returns how many rows changed."""

    linked = 0
    for item in published:
        if store.link_upload(
            thread_id=item.thread_id,
            render_id=item.render_id,
            video_id=item.video_id,
            now=clock(),
        ):
            linked += 1
    return linked
