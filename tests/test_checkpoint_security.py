"""Filesystem boundary tests for private checkpoint storage."""

from __future__ import annotations

import sqlite3
import stat
from pathlib import Path

import pytest

from services.checkpoint_security import (
    _prepare_checkpoint_path,
    dedicated_storage_directory,
    private_sqlite_checkpointer,
)


def test_checkpoint_uses_marked_leaf_without_chmodding_parent(tmp_path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o755)
    shared.chmod(0o755)

    checkpoint = _prepare_checkpoint_path(shared / "checkpoints.sqlite")

    assert stat.S_IMODE(shared.stat().st_mode) == 0o755
    assert checkpoint.parent != shared
    assert stat.S_IMODE(checkpoint.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(checkpoint.stat().st_mode) == 0o600
    assert (checkpoint.parent / ".app-storage").is_file()


def test_missing_storage_base_is_created_as_marked_app_directory(tmp_path) -> None:
    project = tmp_path / "project"
    project.mkdir(mode=0o755)
    project.chmod(0o755)
    configured_base = project / "runs"

    checkpoint = _prepare_checkpoint_path(configured_base / "checkpoints.sqlite")

    assert stat.S_IMODE(project.stat().st_mode) == 0o755
    assert stat.S_IMODE(configured_base.stat().st_mode) == 0o700
    assert (configured_base / ".app-storage").read_text(encoding="ascii") == (
        "alcaraz-attack-pipeline:storage-root:v1\n"
    )
    assert checkpoint.parent.parent == configured_base


def test_checkpoint_rejects_symlinked_legacy_file(tmp_path) -> None:
    target = tmp_path / "target.sqlite"
    target.touch()
    requested = tmp_path / "checkpoints.sqlite"
    requested.symlink_to(target)

    with pytest.raises(ValueError, match="symlink"):
        _prepare_checkpoint_path(requested)


def test_checkpoint_legacy_database_is_copied_not_removed(tmp_path) -> None:
    requested = tmp_path / "checkpoints.sqlite"
    with sqlite3.connect(requested) as connection:
        connection.execute("CREATE TABLE sentinel (value TEXT NOT NULL)")
        connection.execute("INSERT INTO sentinel VALUES ('preserved')")

    checkpoint = _prepare_checkpoint_path(requested)

    assert requested.exists()
    with sqlite3.connect(checkpoint) as connection:
        assert connection.execute("SELECT value FROM sentinel").fetchone() == (
            "preserved",
        )


@pytest.mark.asyncio
async def test_checkpoint_connection_waits_out_a_locked_database(tmp_path) -> None:
    async with private_sqlite_checkpointer(
        tmp_path / "checkpoints.sqlite"
    ) as checkpointer:
        cursor = await checkpointer.conn.execute("PRAGMA busy_timeout")
        row = await cursor.fetchone()

    assert row[0] == 30_000


def test_filesystem_root_is_not_a_storage_base() -> None:
    with pytest.raises(ValueError, match="filesystem root"):
        dedicated_storage_directory(Path("/"), "checkpoints")
