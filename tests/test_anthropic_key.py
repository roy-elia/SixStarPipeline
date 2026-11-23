"""Keychain key handling, redaction, and the tracked-file key scan.

``security`` is never run for real here; subprocess.run is faked.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
from pydantic import SecretStr

import manage_anthropic_key
from services import anthropic_key
from services.anthropic_key import (
    ANTHROPIC_KEY_PATTERN,
    KEYCHAIN_ACCOUNT,
    KEYCHAIN_SERVICE,
    KeyStoreUnavailable,
    MacKeychainBackend,
    UnsupportedKeyBackend,
    env_file_names_forbidden_keys,
    read_api_key,
)
from services.quality_benchmark import _sanitize_optional_text
from services.reviewer_feedback import sanitize_feedback_text

FAKE_KEY = "sk-ant-api03-" + "Kp7" * 30 + "-TESTONLYAA"
REPO = Path(__file__).resolve().parents[1]


class FakeRun:
    def __init__(self, returncode: int = 0, stdout: str = FAKE_KEY + "\n") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        return subprocess.CompletedProcess(argv, self.returncode, self.stdout, None)


def _backend(monkeypatch: pytest.MonkeyPatch, fake: FakeRun, tmp_path: Path) -> MacKeychainBackend:
    binary = tmp_path / "security"
    binary.write_text("")
    monkeypatch.setattr(anthropic_key.subprocess, "run", fake)
    return MacKeychainBackend(security_binary=str(binary))


def test_key_is_read_shell_free_and_never_on_argv(monkeypatch, tmp_path) -> None:
    fake = FakeRun()
    key = _backend(monkeypatch, fake, tmp_path).read()

    assert isinstance(key, SecretStr)
    assert key.get_secret_value() == FAKE_KEY
    assert FAKE_KEY not in repr(key)
    argv, kwargs = fake.calls[0]
    assert argv[1:] == [
        "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT, "-w",
    ]
    assert all(FAKE_KEY not in part for part in argv)
    assert kwargs["shell"] is False
    assert kwargs["stdout"] is subprocess.PIPE
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert set(kwargs["env"]) == {"PATH", "HOME"}


def test_missing_item_reads_as_absent(monkeypatch, tmp_path) -> None:
    backend = _backend(monkeypatch, FakeRun(returncode=44, stdout=""), tmp_path)
    assert backend.read() is None
    with pytest.raises(anthropic_key.AnthropicKeyMissing):
        read_api_key(backend)


def test_keychain_failure_is_not_absent(monkeypatch, tmp_path) -> None:
    backend = _backend(monkeypatch, FakeRun(returncode=51, stdout=""), tmp_path)
    with pytest.raises(KeyStoreUnavailable):
        backend.read()


def test_linux_uses_systemd_credentials_and_other_systems_refuse(monkeypatch) -> None:
    monkeypatch.setattr(anthropic_key.platform, "system", lambda: "Linux")
    assert isinstance(anthropic_key.default_backend(), anthropic_key.SystemdCredentialBackend)
    monkeypatch.setattr(anthropic_key.platform, "system", lambda: "FreeBSD")
    backend = anthropic_key.default_backend()
    assert isinstance(backend, UnsupportedKeyBackend)
    with pytest.raises(KeyStoreUnavailable):
        backend.read()


def test_status_shows_only_the_last_four(monkeypatch, tmp_path, capsys) -> None:
    backend = _backend(monkeypatch, FakeRun(), tmp_path)
    code, payload = manage_anthropic_key.run("status", backend, system="Darwin")
    assert code == 0
    assert payload["present"] is True
    assert payload["last4"] == FAKE_KEY[-4:]
    assert FAKE_KEY not in json.dumps(payload)
    assert FAKE_KEY[:-4] not in json.dumps(payload)


def test_set_prints_the_operator_command_and_takes_no_key() -> None:
    code, payload = manage_anthropic_key.run("set", system="Darwin")
    assert code == 0
    assert payload["run_this_yourself"] == (
        "/usr/bin/security add-generic-password -U -s "
        "com.alcarazattack.anthropic-api-key -a pipeline -w"
    )


def test_delete_uses_the_same_item(monkeypatch, tmp_path) -> None:
    fake = FakeRun(stdout="")
    code, payload = manage_anthropic_key.run(
        "delete", _backend(monkeypatch, fake, tmp_path), system="Darwin"
    )
    assert (code, payload) == (0, {"deleted": True})
    assert fake.calls[0][0][1:] == [
        "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", KEYCHAIN_ACCOUNT,
    ]


def test_env_file_scan_returns_names_only(tmp_path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"ANTHROPIC_API_KEY={FAKE_KEY}\n export ANTHROPIC_AUTH_TOKEN=x\nLLM_PROVIDER=anthropic\n"
    )
    assert env_file_names_forbidden_keys(env_file) == ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"]
    assert env_file_names_forbidden_keys(tmp_path / "missing") == []


def test_every_redactor_strips_anthropic_keys() -> None:
    text = f"provider said: invalid key {FAKE_KEY} (401)"
    assert FAKE_KEY not in sanitize_feedback_text(text, max_length=500)
    assert FAKE_KEY not in (_sanitize_optional_text(text) or "")
    assert FAKE_KEY not in anthropic_key.redact_anthropic_keys(text)


def test_no_tracked_file_contains_an_anthropic_key() -> None:
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO, capture_output=True, check=True
    ).stdout.split(b"\0")
    compiled = re.compile(ANTHROPIC_KEY_PATTERN.pattern.encode())
    offenders = []
    for name in filter(None, listed):
        path = REPO / name.decode()
        if not path.is_file() or path.is_symlink():
            continue
        if compiled.search(path.read_bytes()):
            offenders.append(name.decode())
    assert offenders == []


HOOK = REPO / ".claude" / "hooks" / "block-main-checkout-edits.sh"


def _hook_decision(payload: dict) -> str | None:
    result = subprocess.run(
        ["bash", str(HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
        env={"PATH": "/usr/bin:/bin:/opt/homebrew/bin", "ALCARAZ_ALLOW_MAIN_EDIT": "1"},
    )
    if not result.stdout.strip():
        return None
    return json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"]


@pytest.mark.parametrize(
    "command",
    [
        "/usr/bin/security find-generic-password -s x -a y -w",
        "security dump-keychain",
        "python -c 'print(\"com.alcarazattack.anthropic-api-key\")'",
        "SECURITY FIND-GENERIC-PASSWORD -w",
    ],
)
def test_claude_code_hook_denies_keychain_reads(command: str) -> None:
    assert _hook_decision({"tool_name": "Bash", "tool_input": {"command": command}}) == "deny"


def test_claude_code_hook_allows_ordinary_commands() -> None:
    assert _hook_decision({"tool_name": "Bash", "tool_input": {"command": "git status"}}) is None
    assert (
        _hook_decision(
            {"tool_name": "Bash", "tool_input": {"command": ".venv/bin/python manage_anthropic_key.py status"}}
        )
        is None
    )


def test_settings_deny_keychain_commands() -> None:
    settings = json.loads((REPO / ".claude" / "settings.json").read_text())
    deny = settings["permissions"]["deny"]
    assert "Bash(*find-generic-password*)" in deny
    assert "Bash(*dump-keychain*)" in deny
    assert "Bash(*com.alcarazattack.anthropic-api-key*)" in deny
    matchers = [entry["matcher"] for entry in settings["hooks"]["PreToolUse"]]
    assert "Bash" in matchers
