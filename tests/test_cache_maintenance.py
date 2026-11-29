"""Storage-retention tests for local TTL caches."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import time
from pathlib import Path

import fcntl

import services.cache_maintenance as cache_maintenance
from config import Settings
from models import Platform
from services.audit import AuditService
from services.cache_maintenance import CacheMaintenanceService
from services.candidate_queue import CandidateQueue


def test_prunes_expired_payloads_and_their_companion_locks(tmp_path) -> None:
    source_dir = tmp_path / "sources"
    preview_dir = tmp_path / "previews"
    analysis_dir = tmp_path / "analysis"
    scraper_dir = tmp_path / "scraper"
    source_dir.mkdir()
    preview_dir.mkdir()
    analysis_dir.mkdir()
    scraper_dir.mkdir()
    stale_source = source_dir / "stale.mp4"
    stale_preview = preview_dir / "stale.mp4"
    fresh_source = source_dir / "fresh.mp4"
    lock_file = source_dir / "stale.lock"
    fresh_lock_file = source_dir / "fresh.lock"
    stale_scrape = scraper_dir / "stale.json"
    stale_analysis = analysis_dir / "stale.json"
    for path in (
        stale_source,
        stale_preview,
        fresh_source,
        lock_file,
        fresh_lock_file,
        stale_scrape,
        stale_analysis,
    ):
        path.write_bytes(b"x")
    old_time = time.time() - 60
    os.utime(stale_source, (old_time, old_time))
    os.utime(stale_preview, (old_time, old_time))
    os.utime(lock_file, (old_time, old_time))
    os.utime(fresh_lock_file, (old_time, old_time))
    os.utime(stale_scrape, (old_time, old_time))
    os.utime(stale_analysis, (old_time, old_time))

    settings = Settings(
        mock_mode=True,
        source_cache_dir=source_dir,
        source_preview_cache_dir=preview_dir,
        source_analysis_cache_dir=analysis_dir,
        scraper_cache_dir=scraper_dir,
        source_cache_ttl_seconds=10,
        source_preview_cache_ttl_seconds=10,
        source_analysis_cache_ttl_seconds=10,
        scraper_cache_ttl_seconds=10,
        _env_file=None,
    )
    result = CacheMaintenanceService(settings=settings).prune_expired()

    assert result == {
        "source_preview_files": 1,
        "source_files": 1,
        "source_analysis_files": 1,
        "scraper_files": 1,
    }
    assert not stale_source.exists()
    assert not stale_preview.exists()
    assert not stale_scrape.exists()
    assert not stale_analysis.exists()
    assert fresh_source.exists()
    # The per-entry lock only guards its own payload, so it goes with it instead
    # of accumulating one file per cache entry forever.
    assert not lock_file.exists()
    assert fresh_lock_file.exists()


def test_pruning_skips_payload_held_by_an_active_consumer(tmp_path) -> None:
    payload = tmp_path / "source.mp4"
    payload.write_bytes(b"video")
    old_time = time.time() - 60
    os.utime(payload, (old_time, old_time))
    lock_path = payload.with_suffix(".lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        removed = CacheMaintenanceService._prune_directory(
            tmp_path,
            ttl_seconds=10,
            suffixes={".mp4"},
        )
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    assert removed == 0
    assert payload.exists()
    assert lock_path.exists()


def _media_settings(tmp_path, render_dir) -> Settings:
    return Settings(
        mock_mode=True,
        audit_runs_dir=tmp_path / "runs",
        candidate_queue_path=tmp_path / "runs" / "candidate_queue.sqlite",
        render_output_dir=render_dir,
        render_output_retention_days=3,
        _env_file=None,
    )


def _aged_render_dir(parent, name: str, *, age_days: float) -> Path:
    render_dir = parent / name
    render_dir.mkdir(parents=True)
    (render_dir / f"{name}.mp4").write_bytes(b"video")
    old_time = time.time() - age_days * 86_400
    os.utime(render_dir, (old_time, old_time))
    return render_dir


def test_render_sweep_keeps_bytes_owed_to_a_queued_candidate(tmp_path) -> None:
    render_dir = tmp_path / "renders"
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True)
    settings = _media_settings(tmp_path, render_dir)
    queue = CandidateQueue(settings, runs_dir=runs_dir)
    queue.enqueue(
        thread_id="queued-thread",
        source_platform=Platform.TIKTOK,
        source_key="tiktok:queued",
        destination_platform=Platform.YOUTUBE_SHORTS,
        render_id="remotion-queued",
        content_sha256="a" * 64,
        approval_sha256="b" * 64,
        checkpoint_db=tmp_path / "checkpoints.sqlite",
        runs_dir=runs_dir,
        review_message_id=None,
    )
    queued = _aged_render_dir(
        render_dir / "queued-thread",
        "remotion-queued",
        age_days=30,
    )
    abandoned = _aged_render_dir(
        render_dir / "other-thread",
        "mock-render-old",
        age_days=30,
    )
    fresh = _aged_render_dir(
        render_dir / "other-thread",
        "remotion-fresh",
        age_days=0,
    )

    result = CacheMaintenanceService(settings=settings).prune_expired_media(
        runs_dir=runs_dir
    )

    assert result["expired_render_directories"] == 1
    assert result["render_output_free_bytes"] > 0
    assert queued.exists()
    assert fresh.exists()
    assert not abandoned.exists()


def test_render_sweep_never_touches_the_audit_tree(tmp_path) -> None:
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir()
    settings = _media_settings(tmp_path, runs_dir)
    audit = AuditService(settings, runs_dir=runs_dir)
    audit.record_event("audit-thread", "pipeline_started")
    audit_run_dir = audit.runs_dir / "audit-thread"
    old_time = time.time() - 30 * 86_400
    os.utime(audit_run_dir, (old_time, old_time))

    removed = CacheMaintenanceService(settings=settings)._prune_render_outputs(
        runs_dir
    )

    assert removed == 0
    assert (audit_run_dir / "events.jsonl").exists()


def test_render_sweep_fails_closed_when_the_queue_cannot_be_read(
    tmp_path,
    monkeypatch,
) -> None:
    render_dir = tmp_path / "renders"
    settings = _media_settings(tmp_path, render_dir)
    abandoned = _aged_render_dir(
        render_dir / "other-thread",
        "remotion-old",
        age_days=30,
    )

    def _explode(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cache_maintenance.CandidateQueue, "__init__", _explode)

    removed = CacheMaintenanceService(settings=settings)._prune_render_outputs(None)

    assert removed == 0
    assert abandoned.exists()


def test_idle_approval_locks_are_reclaimed_but_held_locks_survive(tmp_path) -> None:
    runs_dir = tmp_path / "runs"
    lock_root = runs_dir / ".locks"
    lock_root.mkdir(parents=True)
    settings = _media_settings(tmp_path, tmp_path / "renders")
    idle = lock_root / f"{'a' * 64}.approval.lock"
    held = lock_root / f"{'b' * 64}.approval.lock"
    recent = lock_root / f"{'c' * 64}.approval.lock"
    for path in (idle, held, recent):
        path.touch(mode=0o600)
    old_time = time.time() - 30 * 86_400
    os.utime(idle, (old_time, old_time))
    os.utime(held, (old_time, old_time))

    fd = os.open(held, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        removed = CacheMaintenanceService(settings=settings)._prune_approval_locks(
            runs_dir
        )
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    assert removed == 1
    assert not idle.exists()
    assert held.exists()
    assert recent.exists()


def test_the_sweep_removes_the_thread_directory_it_just_emptied(tmp_path) -> None:
    """Only the render directory was collected, never its parent.

    Each cycle leaves one more empty thread directory behind; 66 had built up
    on the live machine. They cost almost no space, but they make the run root
    unreadable and they hide the directories that do still hold bytes.
    """

    render_dir = tmp_path / "renders"
    runs_dir = tmp_path / "runs"
    runs_dir.mkdir(parents=True)
    settings = _media_settings(tmp_path, render_dir)

    emptied = _aged_render_dir(render_dir / "spent-thread", "remotion-old", age_days=30)
    # A sibling that keeps something the sweep may not take.
    kept_parent = render_dir / "mixed-thread"
    _aged_render_dir(kept_parent, "remotion-also-old", age_days=30)
    (kept_parent / "operator-notes.txt").write_text("keep me", encoding="utf-8")

    CacheMaintenanceService(settings=settings).prune_expired_media(runs_dir=runs_dir)

    assert not emptied.exists()
    assert not emptied.parent.exists(), "the emptied thread directory should go too"
    assert kept_parent.exists(), "a thread directory still holding data must survive"
    assert (kept_parent / "operator-notes.txt").exists()


# --- orphaned Remotion render scratch ---------------------------------------
#
# Remotion renders each frame to a JPEG under the system temp directory and
# deletes the lot when it finishes, or on Ctrl-C. The pipeline kills a render
# with SIGTERM then SIGKILL, and neither runs that handler, so every killed
# render leaves its frames behind: 3.3 GB over five days on the live machine,
# against a 4 GB free-disk floor the preflight refuses to start a cycle below.


def _scratch_settings(tmp_path, **updates):
    values = {
        "mock_mode": True,
        "audit_runs_dir": tmp_path / "runs",
        "candidate_queue_path": tmp_path / "runs" / "candidate_queue.sqlite",
        "render_output_dir": tmp_path / "renders",
        "_env_file": None,
    }
    values.update(updates)
    return Settings(**values)


def _idle_service(tmp_path) -> CacheMaintenanceService:
    """A maintenance service on a machine with no render in flight.

    The guard reads the real process table, so a test that just calls the sweep
    passes or fails depending on whether the host happens to be rendering. The
    precondition belongs in the test.
    """

    service = CacheMaintenanceService(settings=_scratch_settings(tmp_path))
    service._render_is_running = lambda: False  # type: ignore[method-assign]
    return service


def _aged_scratch(parent: Path, name: str, *, frames: int, age_hours: float) -> Path:
    directory = parent / name
    directory.mkdir(parents=True)
    for index in range(frames):
        (directory / f"element-{index:04d}.jpeg").write_bytes(b"x" * 16)
    stamp = time.time() - age_hours * 3600
    os.utime(directory, (stamp, stamp))
    return directory


def test_an_orphaned_render_scratch_directory_is_reclaimed(tmp_path) -> None:
    """The leak itself: a killed render's frames are nobody's to delete."""

    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    orphan = _aged_scratch(temp_dir, "react-motion-renderAbCdEf", frames=4, age_hours=30)

    result = _idle_service(tmp_path).prune_expired_media(
        runs_dir=tmp_path / "runs", temp_dirs=[temp_dir]
    )

    assert not orphan.exists()
    assert result["orphaned_render_scratch"] == 1


def test_every_kind_of_render_leftover_is_collected(tmp_path) -> None:
    """A render leaves three directories, not one, and all three are ours."""

    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    frames = _aged_scratch(temp_dir, "react-motion-renderZz", frames=2, age_hours=30)
    assets = _aged_scratch(
        temp_dir, "remotion-v4.0.486-assetsQq", frames=1, age_hours=30
    )
    profile = _aged_scratch(
        temp_dir, "puppeteer_dev_chrome_profile-Ww", frames=1, age_hours=30
    )

    result = _idle_service(tmp_path).prune_expired_media(
        runs_dir=tmp_path / "runs", temp_dirs=[temp_dir]
    )

    assert not frames.exists() and not assets.exists() and not profile.exists()
    assert result["orphaned_render_scratch"] == 3


def test_a_live_render_is_never_swept_out_from_under(tmp_path) -> None:
    """The one way this goes badly wrong.

    A running render's directory looks exactly like an orphan - and `lsof`
    reports no open descriptors on it either, because Remotion writes each
    frame and closes it. Only the running process proves it is in use.
    """

    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    live = _aged_scratch(temp_dir, "react-motion-renderLive", frames=3, age_hours=30)

    service = CacheMaintenanceService(settings=_scratch_settings(tmp_path))
    service._render_is_running = lambda: True  # type: ignore[method-assign]
    result = service.prune_expired_media(
        runs_dir=tmp_path / "runs", temp_dirs=[temp_dir]
    )

    assert live.exists(), "a render in flight must keep its frames"
    assert result["orphaned_render_scratch"] == 0


def test_a_directory_younger_than_the_retention_is_left_alone(tmp_path) -> None:
    """Cover the gap between reading the process table and unlinking."""

    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    fresh = _aged_scratch(temp_dir, "react-motion-renderNew", frames=2, age_hours=0.1)

    result = _idle_service(tmp_path).prune_expired_media(
        runs_dir=tmp_path / "runs", temp_dirs=[temp_dir]
    )

    assert fresh.exists()
    assert result["orphaned_render_scratch"] == 0


def test_nothing_else_in_the_temp_directory_is_touched(tmp_path) -> None:
    """The sweep runs against the shared system temp directory."""

    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    stranger = _aged_scratch(temp_dir, "com.apple.something", frames=1, age_hours=99)
    # A render OUTPUT directory shares the "remotion-" prefix and must survive
    # even if one ever lands here; only the assets scratch carries "-assets".
    output = _aged_scratch(temp_dir, "remotion-c81ef492227f", frames=1, age_hours=99)

    _idle_service(tmp_path).prune_expired_media(
        runs_dir=tmp_path / "runs", temp_dirs=[temp_dir]
    )

    assert stranger.exists()
    assert output.exists()


def test_the_size_of_what_was_reclaimed_is_reported(tmp_path) -> None:
    """The record half of "record, then delete".

    The frame count is the only surviving evidence of where a render died: a
    full 1950 means it rendered every frame and was killed in stitching, while
    a handful means it died in the first seconds. Deleting silently throws away
    the diagnostic for the failure rate this leak is a symptom of.
    """

    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    _aged_scratch(temp_dir, "react-motion-renderOne", frames=7, age_hours=30)
    _aged_scratch(temp_dir, "react-motion-renderTwo", frames=3, age_hours=30)

    result = _idle_service(tmp_path).prune_expired_media(
        runs_dir=tmp_path / "runs", temp_dirs=[temp_dir]
    )

    assert result["reclaimed_render_scratch_frames"] == 10
    assert result["reclaimed_render_scratch_bytes"] == 10 * 16


def test_a_missing_temp_directory_is_not_an_error(tmp_path) -> None:
    result = _idle_service(tmp_path).prune_expired_media(
        runs_dir=tmp_path / "runs", temp_dirs=[tmp_path / "absent"]
    )

    assert result["orphaned_render_scratch"] == 0


def test_the_deepest_render_that_died_is_reported(tmp_path) -> None:
    """Totals alone cannot tell two failure shapes apart.

    A render killed during stitching leaves a full complement of frames; one
    that died on startup leaves a handful. Ten orphans totalling 4000 frames
    could be either. The largest single directory is what separates them, and
    the audit event this rides into only carries integers.
    """

    temp_dir = tmp_path / "tmp"
    temp_dir.mkdir()
    _aged_scratch(temp_dir, "react-motion-renderStitch", frames=9, age_hours=30)
    _aged_scratch(temp_dir, "react-motion-renderEarly", frames=2, age_hours=30)

    result = _idle_service(tmp_path).prune_expired_media(
        runs_dir=tmp_path / "runs", temp_dirs=[temp_dir]
    )

    assert result["largest_render_scratch_frames"] == 9


def test_a_command_that_merely_names_the_renderer_is_not_a_render() -> None:
    """The guard reads every command on the machine, including the watcher.

    A bare substring match sees `pgrep -f renderEdit.mjs` - or any shell, log
    tail or monitoring command carrying the name - as a render in flight, and
    then the sweep never runs at all. Found on the live machine: 13 orphans
    present, nothing rendering, nothing collected.
    """

    render = (
        "/usr/local/bin/node "
        "$HOME/AlcarazAttackPipeline/watermark/scripts/renderEdit.mjs "
        "$HOME/AlcarazAttackPipeline/runs/abc/remotion-def/job.json"
    )
    assert cache_maintenance._command_is_render(render)

    assert not cache_maintenance._command_is_render("pgrep -f renderEdit.mjs")
    assert not cache_maintenance._command_is_render(
        "/bin/zsh -c pgrep -f renderEdit.mjs >/dev/null"
    )
    assert not cache_maintenance._command_is_render("grep renderEdit.mjs run.log")
    assert not cache_maintenance._command_is_render("/usr/sbin/cupsd -l")


def test_the_sweep_covers_the_temp_dir_a_render_actually_used() -> None:
    """Whoever runs maintenance must look where the renderer wrote.

    Under launchd the supervisor has no TMPDIR - the LaunchAgent passes only
    HOME, LANG and PATH - so Node and Python both fall back to /tmp, which is
    where every orphan has ever appeared. An interactive shell DOES set TMPDIR,
    so the same sweep run by hand looks somewhere else and reports zero
    collected, which is indistinguishable from a clean machine.
    """

    roots = cache_maintenance.render_scratch_roots()

    assert Path("/tmp") in roots, "the launchd fallback must always be swept"
    assert Path(tempfile.gettempdir()) in roots
    assert len(roots) == len(set(roots)), "a root must not be swept twice"


def test_no_temp_directory_is_swept_unless_the_caller_names_one(
    tmp_path, monkeypatch
) -> None:
    """Maintenance must not reach outside the directories it was handed.

    Two tests in this file predate the sweep and call prune_expired_media with
    only a runs_dir. While the service resolved the temp roots itself, those
    calls swept the real /tmp, and running the suite deleted render frames off
    the developer's own machine. Sweeping is opt-in: the caller says where, or
    nothing is swept. Standing in for the real roots here is the only way to
    show the service no longer consults them.
    """

    temp_dir = tmp_path / "stands-in-for-slash-tmp"
    temp_dir.mkdir()
    orphan = _aged_scratch(temp_dir, "react-motion-renderQuiet", frames=2, age_hours=99)
    monkeypatch.setattr(
        cache_maintenance, "render_scratch_roots", lambda: [temp_dir]
    )

    result = _idle_service(tmp_path).prune_expired_media(runs_dir=tmp_path / "runs")

    assert orphan.exists(), "an unnamed directory must be left completely alone"
    assert result["orphaned_render_scratch"] == 0
