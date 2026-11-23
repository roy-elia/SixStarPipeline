"""Backups never carry a decrypted systemd credential."""

from __future__ import annotations

import pytest

from backup_private_state import discover_state_files


def test_credential_files_are_not_state(tmp_path) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "run_budget.sqlite").write_bytes(b"x")
    (runs / "anthropic_api_key").write_text("sk-ant-" + "x" * 40)
    found = {path.name for path in discover_state_files(tmp_path)}
    assert found == {"run_budget.sqlite"}


def test_a_symlinked_directory_out_of_the_project_is_refused(tmp_path) -> None:
    project = tmp_path / "project"
    (project / "runs").mkdir(parents=True)
    outside = tmp_path / "run-credentials"
    outside.mkdir()
    (outside / "ledger.sqlite").write_bytes(b"x")
    (project / "runs" / "credentials").symlink_to(outside, target_is_directory=True)
    try:
        found = discover_state_files(project)
    except ValueError as exc:
        assert "escaped the project root" in str(exc)
        return
    # Python versions whose rglob does not follow directory links never see it.
    assert all("credentials" not in str(path) for path in found)


def test_pull_backups_copies_only_encrypted_archives() -> None:
    from pathlib import Path

    script = (Path(__file__).resolve().parents[1] / "deploy" / "oracle-free" / "pull-backups.sh").read_text()
    assert "--include='*.aapbackup' --exclude='*'" in script
    assert "/run/credentials" not in script and "credstore" not in script


@pytest.mark.parametrize("name", ["oauth_tokens.json", "publisher-host.json"])
def test_named_private_json_still_backs_up(tmp_path, name) -> None:
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / name).write_text("{}")
    assert [path.name for path in discover_state_files(tmp_path)] == [name]
