"""The one-host publisher guard that stops a restored copy publishing beside the original."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

import manage_publisher_host
import supervisor
from backup_private_state import discover_state_files, initialize_key, verify_backup
from config import Settings
from services import publisher_host
from services.preflight import PreflightService
from services.publisher_host import (
    PublisherHostError,
    PublisherHostRecord,
    claim,
    current_host_id,
    held_pipeline_locks,
    read_record,
    record_host_at_start,
    release,
    verify_publisher_host,
    write_record,
)


LAPTOP_ID = "a" * 32
CLOUD_ID = "b" * 32
# Captured at import, before the autouse conftest fixture stubs the identity.
_REAL_MACHINE_IDENTIFIER = publisher_host._machine_identifier


def _be(monkeypatch: pytest.MonkeyPatch, machine_id: str | None) -> None:
    monkeypatch.setattr(publisher_host, "_machine_identifier", lambda: machine_id)


def _settings(record: Path, **overrides: object) -> Settings:
    return Settings(
        mock_mode=True,
        publisher_host_record_path=record,
        _env_file=None,
        **overrides,
    )


def test_host_id_is_a_digest_not_the_raw_machine_id(monkeypatch) -> None:
    _be(monkeypatch, LAPTOP_ID)
    laptop = current_host_id()
    _be(monkeypatch, CLOUD_ID)

    assert len(laptop) == 32
    assert LAPTOP_ID not in laptop
    assert current_host_id() != laptop


def test_undeterminable_host_fails_closed(monkeypatch, tmp_path) -> None:
    _be(monkeypatch, None)

    with pytest.raises(PublisherHostError, match="could not be determined"):
        verify_publisher_host(_settings(tmp_path / "host.json"))
    assert record_host_at_start(tmp_path / "host.json") is not None
    assert not (tmp_path / "host.json").exists()


def test_linux_identity_reads_machine_id(monkeypatch, tmp_path) -> None:
    machine_id = tmp_path / "machine-id"
    machine_id.write_text(f"{CLOUD_ID}\n")
    monkeypatch.setattr(publisher_host.sys, "platform", "linux")
    monkeypatch.setattr(
        publisher_host,
        "_LINUX_MACHINE_ID_PATHS",
        (tmp_path / "missing", machine_id),
    )

    assert _REAL_MACHINE_IDENTIFIER() == CLOUD_ID


def test_linux_identity_rejects_malformed_machine_id(monkeypatch, tmp_path) -> None:
    machine_id = tmp_path / "machine-id"
    machine_id.write_text("not-a-machine-id\n")
    monkeypatch.setattr(publisher_host.sys, "platform", "linux")
    monkeypatch.setattr(publisher_host, "_LINUX_MACHINE_ID_PATHS", (machine_id,))

    assert _REAL_MACHINE_IDENTIFIER() is None


def test_macos_identity_reads_platform_uuid_without_a_shell(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        calls.append(command)
        assert "shell" not in kwargs
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=b'  "IOPlatformUUID" = "12345678-ABCD-ABCD-ABCD-1234567890AB"\n',
        )

    monkeypatch.setattr(publisher_host.sys, "platform", "darwin")
    monkeypatch.setattr(publisher_host.subprocess, "run", fake_run)

    assert _REAL_MACHINE_IDENTIFIER() == "12345678-ABCD-ABCD-ABCD-1234567890AB"
    assert calls == [["/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice"]]


def test_unknown_platform_has_no_identity(monkeypatch) -> None:
    monkeypatch.setattr(publisher_host.sys, "platform", "win32")

    assert _REAL_MACHINE_IDENTIFIER() is None


def test_start_claims_a_missing_record_as_a_private_file(monkeypatch, tmp_path) -> None:
    _be(monkeypatch, LAPTOP_ID)
    path = tmp_path / "runs" / "publisher-host.json"

    assert record_host_at_start(path) is None

    record = read_record(path)
    assert record.status == "active"
    assert record.host_id == current_host_id()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert LAPTOP_ID not in path.read_text()
    assert verify_publisher_host(_settings(path)) is False


def test_start_never_overwrites_another_hosts_record(monkeypatch, tmp_path) -> None:
    path = tmp_path / "publisher-host.json"
    _be(monkeypatch, LAPTOP_ID)
    claim(path, force=True)
    before = path.read_bytes()
    _be(monkeypatch, CLOUD_ID)

    warning = record_host_at_start(path)

    assert warning is not None and "not the recorded publisher" in warning
    assert path.read_bytes() == before
    with pytest.raises(PublisherHostError, match="another machine"):
        verify_publisher_host(_settings(path))


def test_start_never_repairs_an_unreadable_record(monkeypatch, tmp_path) -> None:
    _be(monkeypatch, LAPTOP_ID)
    path = tmp_path / "publisher-host.json"
    path.write_text("{not json")

    assert "unreadable" in (record_host_at_start(path) or "")
    assert path.read_text() == "{not json"
    with pytest.raises(PublisherHostError, match="unreadable"):
        verify_publisher_host(_settings(path))


def test_missing_record_refuses_publishing(monkeypatch, tmp_path) -> None:
    _be(monkeypatch, LAPTOP_ID)

    with pytest.raises(PublisherHostError, match="missing"):
        verify_publisher_host(_settings(tmp_path / "publisher-host.json"))


def test_symlinked_record_is_refused(monkeypatch, tmp_path) -> None:
    _be(monkeypatch, LAPTOP_ID)
    target = tmp_path / "real.json"
    claim(target, force=True)
    link = tmp_path / "publisher-host.json"
    link.symlink_to(target)

    with pytest.raises(PublisherHostError, match="not a regular file"):
        verify_publisher_host(_settings(link))
    with pytest.raises(PublisherHostError):
        write_record(link, read_record(target))


def test_active_record_must_name_a_host() -> None:
    with pytest.raises(ValueError):
        PublisherHostRecord(
            status="active",
            host_id=None,
            hostname="laptop",
            recorded_at=datetime.now(timezone.utc),
        )


def test_cutover_release_then_claim_moves_publishing(monkeypatch, tmp_path) -> None:
    laptop_path = tmp_path / "laptop" / "publisher-host.json"
    _be(monkeypatch, LAPTOP_ID)
    claim(laptop_path, force=True)

    released = release(laptop_path)
    assert released.status == "released"
    with pytest.raises(PublisherHostError, match="released"):
        verify_publisher_host(_settings(laptop_path))
    # A restarted laptop supervisor must not quietly take it back.
    assert record_host_at_start(laptop_path) is not None
    assert read_record(laptop_path).status == "released"

    # The released record travels in the backup to the cloud host.
    cloud_path = tmp_path / "cloud" / "publisher-host.json"
    cloud_path.parent.mkdir()
    cloud_path.write_bytes(laptop_path.read_bytes())
    _be(monkeypatch, CLOUD_ID)
    with pytest.raises(PublisherHostError, match="released"):
        verify_publisher_host(_settings(cloud_path))

    claim(cloud_path)

    assert verify_publisher_host(_settings(cloud_path)) is False


def test_claim_from_another_active_host_requires_force_and_its_name(
    monkeypatch,
    tmp_path,
) -> None:
    path = tmp_path / "publisher-host.json"
    _be(monkeypatch, LAPTOP_ID)
    claim(path, force=True)
    laptop_name = read_record(path).hostname
    _be(monkeypatch, CLOUD_ID)

    with pytest.raises(PublisherHostError, match="--confirm-host"):
        claim(path)
    with pytest.raises(PublisherHostError, match="must name the recorded owner"):
        claim(path, force=True)
    with pytest.raises(PublisherHostError, match="must name the recorded owner"):
        claim(path, force=True, confirm_host="some-other-machine")

    claim(path, force=True, confirm_host=laptop_name)
    assert verify_publisher_host(_settings(path)) is False


def test_claim_of_a_missing_or_unreadable_record_requires_force(
    monkeypatch,
    tmp_path,
) -> None:
    """Either means the old host was not released through the backup."""

    _be(monkeypatch, CLOUD_ID)
    missing = tmp_path / "missing.json"
    unreadable = tmp_path / "unreadable.json"
    unreadable.write_text("{not json")

    for path in (missing, unreadable):
        with pytest.raises(PublisherHostError, match="not released"):
            claim(path)
        claim(path, force=True)
        assert verify_publisher_host(_settings(path)) is False


def test_release_of_a_missing_record_writes_it_released(monkeypatch, tmp_path) -> None:
    """A Mac that has not run a live cycle since the guard shipped can hand off."""

    _be(monkeypatch, LAPTOP_ID)
    path = tmp_path / "runs" / "publisher-host.json"

    assert release(path).status == "released"
    assert read_record(path).status == "released"
    with pytest.raises(PublisherHostError, match="released"):
        verify_publisher_host(_settings(path))


def test_release_refuses_an_unreadable_record(monkeypatch, tmp_path) -> None:
    _be(monkeypatch, LAPTOP_ID)
    path = tmp_path / "publisher-host.json"
    path.write_text("{not json")

    with pytest.raises(PublisherHostError, match="unreadable"):
        release(path)
    assert path.read_text() == "{not json"


def test_release_is_idempotent(monkeypatch, tmp_path) -> None:
    path = tmp_path / "publisher-host.json"
    _be(monkeypatch, LAPTOP_ID)
    claim(path, force=True)

    first = release(path)
    assert release(path) == first


def test_release_requires_ownership(monkeypatch, tmp_path) -> None:
    path = tmp_path / "publisher-host.json"
    _be(monkeypatch, LAPTOP_ID)
    claim(path, force=True)
    _be(monkeypatch, CLOUD_ID)

    with pytest.raises(PublisherHostError, match="does not own"):
        release(path)


def test_override_covers_only_another_named_host(monkeypatch, tmp_path) -> None:
    path = tmp_path / "publisher-host.json"
    _be(monkeypatch, LAPTOP_ID)
    claim(path, force=True)
    _be(monkeypatch, CLOUD_ID)

    assert verify_publisher_host(
        _settings(path, publisher_host_guard_override=True)
    ) is True
    with pytest.raises(PublisherHostError, match="missing"):
        verify_publisher_host(
            _settings(tmp_path / "absent.json", publisher_host_guard_override=True)
        )
    _be(monkeypatch, None)
    with pytest.raises(PublisherHostError, match="could not be determined"):
        verify_publisher_host(_settings(path, publisher_host_guard_override=True))


def test_override_defaults_off() -> None:
    assert Settings(_env_file=None).publisher_host_guard_override is False


def test_preflight_refuses_a_restored_copy(monkeypatch, tmp_path) -> None:
    path = tmp_path / "publisher-host.json"
    _be(monkeypatch, LAPTOP_ID)
    claim(path, force=True)
    _be(monkeypatch, CLOUD_ID)
    preflight = PreflightService(settings=_settings(path))

    with pytest.raises(ValueError, match="publisher-host guard: the recorded publisher"):
        preflight._validate_publisher_host()


def test_preflight_claims_a_missing_record_for_this_host(monkeypatch, tmp_path) -> None:
    path = tmp_path / "publisher-host.json"
    _be(monkeypatch, LAPTOP_ID)
    preflight = PreflightService(settings=_settings(path))

    assert preflight._validate_publisher_host() == "this machine is the recorded publisher"
    assert read_record(path).host_id == current_host_id()


def test_supervisor_start_reports_but_does_not_overwrite(
    monkeypatch,
    tmp_path,
    capsys,
) -> None:
    path = tmp_path / "publisher-host.json"
    _be(monkeypatch, LAPTOP_ID)
    claim(path, force=True)
    before = path.read_bytes()
    _be(monkeypatch, CLOUD_ID)

    supervisor._record_publisher_host(path)

    assert "not the recorded publisher" in capsys.readouterr().err
    assert path.read_bytes() == before


def test_backup_carries_the_publisher_host_record(monkeypatch, tmp_path) -> None:
    _be(monkeypatch, LAPTOP_ID)
    record = tmp_path / "runs" / "publisher-host.json"
    claim(record, force=True)

    assert record in discover_state_files(tmp_path)


def test_cli_release_and_status(monkeypatch, tmp_path, capsys) -> None:
    path = tmp_path / "publisher-host.json"
    monkeypatch.setenv("PUBLISHER_HOST_RECORD_PATH", str(path))
    monkeypatch.setattr(
        manage_publisher_host,
        "get_settings",
        lambda: Settings(_env_file=None),
    )
    _be(monkeypatch, LAPTOP_ID)

    assert manage_publisher_host.main(["status"]) == 1
    assert "missing" in json.loads(capsys.readouterr().out)["error"]
    assert manage_publisher_host.main(["claim"]) == 1
    assert "not released" in json.loads(capsys.readouterr().out)["error"]
    assert manage_publisher_host.main(["claim", "--force"]) == 0
    assert json.loads(capsys.readouterr().out)["this_machine_publishes"] is True
    assert manage_publisher_host.main(["release"]) == 0
    released = json.loads(capsys.readouterr().out)
    assert released["status"] == "released"
    assert released["this_machine_publishes"] is False


@pytest.mark.parametrize(
    "argv",
    [
        ["release", "--force"],
        ["handoff", "--force"],
        ["status", "--confirm-host", "laptop"],
        ["claim", "--confirm-host", "laptop"],
    ],
)
def test_cli_rejects_misplaced_force_flags(argv: list[str]) -> None:
    with pytest.raises(SystemExit):
        manage_publisher_host.main(argv)


def _handoff_project(monkeypatch, tmp_path) -> tuple[Path, Path]:
    monkeypatch.chdir(tmp_path)
    record = tmp_path / "runs" / "publisher-host.json"
    monkeypatch.setenv("PUBLISHER_HOST_RECORD_PATH", str(record))
    monkeypatch.setattr(
        manage_publisher_host,
        "get_settings",
        lambda: Settings(_env_file=None),
    )
    _be(monkeypatch, LAPTOP_ID)
    claim(record, force=True)
    key = tmp_path / "keys" / "backup.key"
    initialize_key(key)
    return record, key


def test_handoff_releases_then_backs_up_the_released_record(
    monkeypatch,
    tmp_path,
    capsys,
) -> None:
    record, key = _handoff_project(monkeypatch, tmp_path)
    output = tmp_path / "backups"

    code = manage_publisher_host.main(
        ["handoff", "--key-file", str(key), "--output-dir", str(output)]
    )

    result = json.loads(capsys.readouterr().out)
    assert code == 0, result
    assert result["status"] == "released"
    assert read_record(record).status == "released"
    manifest = verify_backup(Path(result["backup"]), key)
    assert "publisher-host.json" in json.dumps(manifest, default=str)


def test_handoff_refuses_while_a_supervisor_holds_its_lock(
    monkeypatch,
    tmp_path,
    capsys,
) -> None:
    record, key = _handoff_project(monkeypatch, tmp_path)
    lock = tmp_path / "runs" / "com.example.supervisor.lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        code = manage_publisher_host.main(
            ["handoff", "--key-file", str(key), "--output-dir", str(tmp_path / "b")]
        )
    finally:
        os.close(fd)

    result = json.loads(capsys.readouterr().out)
    assert code == 1
    assert "com.example.supervisor.lock" in result["error"]
    assert read_record(record).status == "active"
    assert not (tmp_path / "b").exists()


def test_lock_probe_ignores_free_locks(tmp_path) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "x.supervisor.lock").write_text("")
    (runs / "x.scheduler.lock").write_text("")
    (runs / "unrelated.lock").write_text("")

    assert held_pipeline_locks(runs) == []
    assert held_pipeline_locks(tmp_path / "absent") == []
