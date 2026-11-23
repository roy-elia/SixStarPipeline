from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from backup_private_state import (
    VERIFICATION_RECEIPT,
    create_backup,
    extract_backup,
    initialize_key,
    load_key,
    main as backup_main,
    prune_verified_backups,
    run_recovery_drill,
    verify_backup,
)


def _create_sqlite(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, value TEXT)")
        connection.execute("INSERT INTO events (value) VALUES ('approved')")


def test_create_verify_and_extract_private_state(tmp_path: Path) -> None:
    project = tmp_path / "project"
    runs = project / "runs"
    token_path = runs / ".secrets" / "oauth_tokens.json"
    token_path.parent.mkdir(parents=True)
    token_path.write_text('{"youtube":{"refresh_token":"private"}}', encoding="utf-8")
    os.chmod(token_path, 0o600)
    (project / ".env").parent.mkdir(parents=True, exist_ok=True)
    (project / ".env").write_text("MOCK_MODE=true\n", encoding="utf-8")
    _create_sqlite(runs / ".alcaraz-attack-pipeline-ledgers" / "rights.sqlite")

    key_path = runs / ".secrets" / "private-backup.key"
    assert initialize_key(key_path) is True
    assert initialize_key(key_path) is False
    assert len(load_key(key_path)) == 32

    backup, manifest = create_backup(
        project_root=project,
        key_path=key_path,
        output_dir=runs / "backups",
        now=datetime(2026, 7, 24, 12, 0, tzinfo=timezone.utc),
    )

    assert backup.exists()
    assert backup.stat().st_mode & 0o777 == 0o600
    assert backup.read_bytes()[:1] != b"{"
    assert len(manifest["entries"]) == 3
    assert manifest["consistency"] == "per_file"
    assert manifest["machine_restore"]["python"]
    assert manifest["machine_restore"]["sqlite"]
    assert "backup encryption key" in manifest["excluded_by_design"]
    sqlite_entry = next(
        entry for entry in manifest["entries"] if entry["kind"] == "sqlite"
    )
    assert sqlite_entry["integrity"] == "quick_check:ok"
    verified = verify_backup(backup, key_path)
    assert verified == manifest

    restored = tmp_path / "restored"
    extract_backup(backup, key_path, restored)
    assert (restored / ".env").read_text(encoding="utf-8") == "MOCK_MODE=true\n"
    assert (
        restored / "runs" / ".secrets" / "oauth_tokens.json"
    ).read_text(encoding="utf-8") == '{"youtube":{"refresh_token":"private"}}'
    with sqlite3.connect(
        restored
        / "runs"
        / ".alcaraz-attack-pipeline-ledgers"
        / "rights.sqlite"
    ) as connection:
        assert connection.execute("SELECT value FROM events").fetchone() == ("approved",)


def test_cli_leaves_a_private_verification_freshness_receipt(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".env").write_text("MOCK_MODE=true\n", encoding="utf-8")
    key_path = tmp_path / "key"
    output_dir = tmp_path / "backups"
    initialize_key(key_path)

    result = backup_main(
        (
            "create",
            "--project-root",
            str(project),
            "--key-file",
            str(key_path),
            "--output-dir",
            str(output_dir),
        )
    )

    receipt = output_dir / VERIFICATION_RECEIPT
    assert result == 0
    assert receipt.is_file()
    assert receipt.stat().st_mode & 0o777 == 0o600
    payload = json.loads(receipt.read_text(encoding="utf-8"))
    assert payload["verified_at"]
    assert payload["action"] == "create"
    assert payload["archive_name"].endswith(".aapbackup")
    assert payload["manifest_created_at"]


def test_recovery_drill_restores_disposable_copy_and_records_receipt(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".env").write_text("MOCK_MODE=true\n", encoding="utf-8")
    _create_sqlite(project / "runs" / "state.sqlite")
    key_path = tmp_path / "key"
    initialize_key(key_path)
    backup, _ = create_backup(
        project_root=project,
        key_path=key_path,
        output_dir=tmp_path / "backups",
    )

    result = run_recovery_drill(backup, key_path)

    assert result["restored"] is True
    receipt = json.loads(
        (backup.parent / VERIFICATION_RECEIPT).read_text(encoding="utf-8")
    )
    assert receipt["action"] == "drill"


def test_retention_prunes_only_old_verified_archives_beyond_keep_floor(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".env").write_text("MOCK_MODE=true\n", encoding="utf-8")
    key_path = tmp_path / "key"
    initialize_key(key_path)
    backup_dir = tmp_path / "backups"
    archives = []
    for day in (1, 2, 3):
        archive, _ = create_backup(
            project_root=project,
            key_path=key_path,
            output_dir=backup_dir,
            now=datetime(2026, 1, day, tzinfo=timezone.utc),
        )
        timestamp = datetime(2026, 1, day, tzinfo=timezone.utc).timestamp()
        os.utime(archive, (timestamp, timestamp))
        archives.append(archive)

    preview = prune_verified_backups(
        backup_dir,
        key_path,
        keep_latest=2,
        minimum_age_days=30,
        apply=False,
        now=datetime(2026, 6, 1, tzinfo=timezone.utc),
    )
    applied = prune_verified_backups(
        backup_dir,
        key_path,
        keep_latest=2,
        minimum_age_days=30,
        apply=True,
        now=datetime(2026, 6, 1, tzinfo=timezone.utc),
    )

    assert preview["candidates"] == [archives[0].name]
    assert preview["deleted"] == []
    assert applied["deleted"] == [archives[0].name]
    assert not archives[0].exists()
    assert archives[1].exists() and archives[2].exists()


def test_tampered_backup_is_rejected(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".env").write_text("MOCK_MODE=true\n", encoding="utf-8")
    key_path = tmp_path / "key"
    initialize_key(key_path)
    backup, _ = create_backup(
        project_root=project,
        key_path=key_path,
        output_dir=tmp_path / "backups",
    )
    payload = bytearray(backup.read_bytes())
    payload[-1] ^= 1
    backup.write_bytes(payload)

    with pytest.raises(ValueError, match="authentication failed"):
        verify_backup(backup, key_path)


def test_key_stored_beside_archives_is_reported(tmp_path: Path, capsys) -> None:
    project = tmp_path / "project"
    runs = project / "runs"
    runs.mkdir(parents=True)
    (project / ".env").write_text("MOCK_MODE=true\n", encoding="utf-8")
    key_path = runs / ".secrets" / "private-backup.key"
    initialize_key(key_path)

    create_backup(
        project_root=project,
        key_path=key_path,
        output_dir=runs / "backups",
    )
    colocated = capsys.readouterr().err

    assert "backup_key_stored_with_archives" in colocated
    assert str(key_path.resolve()) in colocated

    outside_key = tmp_path / "outside" / "private-backup.key"
    initialize_key(outside_key)
    create_backup(
        project_root=project,
        key_path=outside_key,
        output_dir=runs / "backups",
    )

    assert capsys.readouterr().err == ""


def test_key_permissions_are_enforced(tmp_path: Path) -> None:
    key_path = tmp_path / "key"
    initialize_key(key_path)
    os.chmod(key_path, 0o644)

    with pytest.raises(PermissionError, match="0600"):
        load_key(key_path)


def test_symlinked_state_file_is_rejected(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    target = tmp_path / "outside-env"
    target.write_text("SECRET=value\n", encoding="utf-8")
    (project / ".env").symlink_to(target)
    key_path = tmp_path / "key"
    initialize_key(key_path)

    with pytest.raises(ValueError, match="must not be a symlink"):
        create_backup(
            project_root=project,
            key_path=key_path,
            output_dir=tmp_path / "backups",
        )
