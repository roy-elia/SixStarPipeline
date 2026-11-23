"""The worker renders, writes and delivers the weekly digest."""

from __future__ import annotations

from pathlib import Path

import pytest

from config import Settings

import digest_worker
import services.weekly_digest as weekly_digest_module


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return Settings(
        telegram_review_registry_path=tmp_path / "telegram-reviews.sqlite",
        publish_ledger_path=tmp_path / "publish_ledger.sqlite",
        competitor_intelligence_ledger_path=tmp_path / "competitor.sqlite",
        youtube_performance_ledger_path=tmp_path / "performance.sqlite",
        mock_mode=True,
        _env_file=None,
    )


def test_send_writes_the_report_and_attaches_it(
    tmp_path, monkeypatch, settings
) -> None:
    sent: dict[str, object] = {}

    async def _fake_send_document(path, *, caption, settings=None, client=None):
        sent["path"] = Path(path)
        sent["caption"] = caption

    async def _fake_send_alert(message, *, settings=None, client=None):
        sent["message"] = message

    monkeypatch.setattr(digest_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(digest_worker, "send_document", _fake_send_document)
    monkeypatch.setattr(digest_worker, "send_operational_alert", _fake_send_alert)
    monkeypatch.setattr(digest_worker, "REPORT_DIR", tmp_path)

    exit_code = digest_worker.main(["--send", "--lock-path", str(tmp_path / "lock")])

    assert exit_code == 0
    assert sent["path"].exists()
    assert sent["path"].suffix == ".html"
    assert "message" in sent


def test_a_document_failure_does_not_fail_the_digest(
    tmp_path, monkeypatch, settings
) -> None:
    """The summary already landed; the attachment is a convenience on top."""

    async def _boom(path, *, caption, settings=None, client=None):
        raise RuntimeError("telegram is down")

    async def _fake_send_alert(message, *, settings=None, client=None):
        return None

    monkeypatch.setattr(digest_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(digest_worker, "send_document", _boom)
    monkeypatch.setattr(digest_worker, "send_operational_alert", _fake_send_alert)
    monkeypatch.setattr(digest_worker, "REPORT_DIR", tmp_path)

    assert digest_worker.main(["--send", "--lock-path", str(tmp_path / "lock")]) == 0


def test_the_deep_report_is_built_exactly_once_per_run(
    tmp_path, monkeypatch, settings
) -> None:
    """The summary and the attachment must come from the same instant.

    build_digest used to build its own DeepReport internally, and the worker
    built a second one afterwards for the attachment - two ledger reads, two
    timestamps that could disagree. Both the module the worker calls directly
    and the one build_digest used to call internally are patched, so a
    regression in either place would be caught.
    """

    calls: list[object] = []
    real_build_deep_report = digest_worker.build_deep_report

    def _counting_build_deep_report(*args, **kwargs):
        calls.append((args, kwargs))
        return real_build_deep_report(*args, **kwargs)

    async def _fake_send_document(path, *, caption, settings=None, client=None):
        return None

    async def _fake_send_alert(message, *, settings=None, client=None):
        return None

    monkeypatch.setattr(digest_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(digest_worker, "build_deep_report", _counting_build_deep_report)
    monkeypatch.setattr(
        weekly_digest_module, "build_deep_report", _counting_build_deep_report
    )
    monkeypatch.setattr(digest_worker, "send_document", _fake_send_document)
    monkeypatch.setattr(digest_worker, "send_operational_alert", _fake_send_alert)
    monkeypatch.setattr(digest_worker, "REPORT_DIR", tmp_path)

    exit_code = digest_worker.main(["--send", "--lock-path", str(tmp_path / "lock")])

    assert exit_code == 0
    assert len(calls) == 1

    calls.clear()
    # The no-send path must not become more expensive than the send path: a
    # plain render still needs the deep report for its actions section, so it
    # was already built once before this fix - it must stay at once, not zero.
    exit_code = digest_worker.main(["--lock-path", str(tmp_path / "lock2")])

    assert exit_code == 0
    assert len(calls) == 1


def test_without_send_nothing_is_written_or_delivered(
    tmp_path, monkeypatch, settings
) -> None:
    """Rendering a digest must not be a way to accidentally send one."""

    async def _fail(*args, **kwargs):
        raise AssertionError("nothing may be sent without --send")

    monkeypatch.setattr(digest_worker, "get_settings", lambda: settings)
    monkeypatch.setattr(digest_worker, "send_document", _fail)
    monkeypatch.setattr(digest_worker, "send_operational_alert", _fail)
    monkeypatch.setattr(digest_worker, "REPORT_DIR", tmp_path)

    assert digest_worker.main(["--lock-path", str(tmp_path / "lock")]) == 0
    assert list(tmp_path.glob("*.html")) == []
