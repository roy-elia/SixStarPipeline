"""The render job must outlive the render that used it.

A finished render leaves only its mp4 behind: the job file that produced it is
written into the work directory and then deleted with the downloaded source.
That is what made the truncated-ending report undiagnosable — the clip ranges,
playback rates and roles that produced the video were gone, so the edit could
not be replayed or compared against its source.

The job is a few hundred bytes of clip timings with no credentials in it, so
keeping it beside the output costs nothing and makes the next bad render
reproducible.
"""

from __future__ import annotations

import json
from pathlib import Path

from config import Settings
from services.renderer import VideoRenderService


def _service(tmp_path: Path) -> VideoRenderService:
    return VideoRenderService(
        settings=Settings(mock_mode=True, render_output_dir=tmp_path, _env_file=None)
    )


def test_the_kept_job_is_not_the_one_the_render_deletes(tmp_path) -> None:
    """The durable copy must not share a path with the transient job file."""

    kept = _service(tmp_path).render_job_path(tmp_path, "abc123")

    assert kept != tmp_path / "job.json"
    assert kept.parent == tmp_path
    # Named off the render so it sits beside abc123.mp4 and sorts with it.
    assert kept.name.startswith("abc123")
    assert kept.suffix == ".json"


def test_the_kept_job_records_exactly_what_was_rendered(tmp_path) -> None:
    job = {
        "compositionId": "AlcarazEdit",
        "outputPath": str(tmp_path / "abc123.mp4"),
        "inputProps": {
            "sourceSrc": "source.mp4",
            "clips": [
                {
                    "startInSeconds": 3,
                    "endInSeconds": 5,
                    "overlayText": None,
                    "role": "replay",
                    "playbackRate": 0.5,
                }
            ],
        },
    }
    service = _service(tmp_path)
    kept = service.render_job_path(tmp_path, "abc123")

    service.persist_render_job(job, kept)

    assert json.loads(kept.read_text(encoding="utf-8")) == job


def test_the_kept_job_is_readable_only_by_its_owner(tmp_path) -> None:
    """Work directories are 0700; the job inside inherits that expectation."""

    service = _service(tmp_path)
    kept = service.render_job_path(tmp_path, "abc123")

    service.persist_render_job({"compositionId": "AlcarazEdit"}, kept)

    assert kept.stat().st_mode & 0o777 == 0o600


def test_keeping_the_job_never_fails_the_render(tmp_path) -> None:
    """Diagnostics are not worth losing a finished render over."""

    service = _service(tmp_path)
    unwritable = tmp_path / "missing-dir" / "abc123.job.json"

    # Must not raise: the render that produced the output has already succeeded.
    service.persist_render_job({"compositionId": "AlcarazEdit"}, unwritable)

    assert not unwritable.exists()
