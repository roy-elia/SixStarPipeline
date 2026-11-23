"""The host extraction probe runs the pipeline's own command and prints no identifiers."""

from __future__ import annotations

import importlib.util
import json
import subprocess

import pytest

import probe_source_extraction
from config import Settings
from services import ytdlp_impersonation


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(
        probe_source_extraction,
        "get_settings",
        lambda: Settings(mock_mode=True, scraper_cache_dir=tmp_path, _env_file=None),
    )


def _curl_cffi(monkeypatch: pytest.MonkeyPatch, installed: bool) -> None:
    real = importlib.util.find_spec
    monkeypatch.setattr(
        ytdlp_impersonation.importlib.util,
        "find_spec",
        lambda name, *a, **k: (object() if installed else None)
        if name == "curl_cffi"
        else real(name, *a, **k),
    )


def test_tiktok_probe_uses_the_discovery_command(monkeypatch) -> None:
    _curl_cffi(monkeypatch, True)
    commands: list[list[str]] = []

    def fake_run(command, **kwargs):
        commands.append(command)
        assert kwargs["timeout"] > 0
        return subprocess.CompletedProcess(
            command, 0, stdout=b'{"id":"1"}\n{"id":"2"}\n', stderr=b""
        )

    results = probe_source_extraction.probe(
        platform="tiktok",
        accounts=["example_creator_e"],
        impersonate=True,
        run=fake_run,
    )

    assert commands[0][-2:] == ["--", "https://www.tiktok.com/@example_creator_e"]
    assert commands[0][commands[0].index("--impersonate") + 1] == "chrome"
    assert results == [
        {
            "account": "example_creator_e",
            "ok": True,
            "exit": 0,
            "entries": 2,
            "impersonate_flag": True,
            "seconds": results[0]["seconds"],
        }
    ]


def test_blocked_probe_reports_a_redacted_error(monkeypatch) -> None:
    def fake_run(command, **_kwargs):
        return subprocess.CompletedProcess(
            command,
            1,
            stdout=b"",
            stderr=b"ERROR: blocked at https://www.tiktok.com/@x/video/1",
        )

    [result] = probe_source_extraction.probe(
        platform="tiktok",
        accounts=["example_creator_e"],
        impersonate=False,
        run=fake_run,
    )

    assert result["ok"] is False
    assert "https://" not in str(result["error"])
    assert "[redacted-url]" in str(result["error"])


def test_impersonation_without_curl_cffi_fails_closed(monkeypatch, capsys) -> None:
    _curl_cffi(monkeypatch, False)

    code = probe_source_extraction.main(
        ["--platform", "tiktok", "--accounts", "example_creator_e", "--impersonate"]
    )

    assert code == 2
    assert "curl_cffi" in json.loads(capsys.readouterr().out)["error"]


def test_impersonation_is_tiktok_only() -> None:
    with pytest.raises(SystemExit):
        probe_source_extraction.main(
            ["--platform", "youtube", "--accounts", "atptour", "--impersonate"]
        )
