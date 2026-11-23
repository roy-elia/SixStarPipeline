"""Private application storage and strict LangGraph checkpoint construction."""

from __future__ import annotations

import errno
import os
import sqlite3
import stat
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator
from urllib.parse import quote

import aiosqlite
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver


APP_STORAGE_PREFIX = ".alcaraz-attack-pipeline"
APP_MARKER_NAME = ".app-storage"
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


def dedicated_storage_path(requested_path: Path, category: str) -> Path:
    """Return the protected location corresponding to a configured file path."""

    requested = _absolute_path(requested_path)
    if requested.name in {"", ".", ".."}:
        raise ValueError("private storage path must name a file")
    return dedicated_storage_directory(requested.parent, category) / requested.name


def dedicated_storage_directory(base: Path, category: str) -> Path:
    """Return a deterministic application-owned leaf below an unmodified base."""

    normalized_category = _normalize_category(category)
    absolute_base = _absolute_path(base)
    if absolute_base == Path(absolute_base.anchor):
        raise ValueError("private storage base must not be the filesystem root")
    return absolute_base / f"{APP_STORAGE_PREFIX}-{normalized_category}"


def ensure_dedicated_storage_directory(base: Path, category: str) -> Path:
    """Create and validate a marked private leaf without chmodding its parents."""

    storage_dir = dedicated_storage_directory(base, category)
    base_fd = _open_or_create_storage_base(storage_dir.parent)
    try:
        try:
            os.mkdir(storage_dir.name, mode=0o700, dir_fd=base_fd)
        except FileExistsError:
            pass
        leaf_fd = _open_child_directory(base_fd, storage_dir.name)
    finally:
        os.close(base_fd)
    try:
        metadata = os.fstat(leaf_fd)
        _require_owned_directory(metadata, "private storage directory")
        _claim_or_validate_marker(leaf_fd, category)
        os.fchmod(leaf_fd, 0o700)
    finally:
        os.close(leaf_fd)
    return storage_dir


def ensure_private_subdirectory(
    parent: Path,
    name: str,
    *,
    parent_category: str,
    category: str,
) -> Path:
    """Create one marked private child beneath a validated application directory."""

    if not name or name in {".", ".."} or os.sep in name:
        raise ValueError("private subdirectory name is unsafe")
    parent_fd = open_app_directory(parent, parent_category)
    try:
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent_fd)
        except FileExistsError:
            pass
        child_fd = _open_child_directory(parent_fd, name)
    finally:
        os.close(parent_fd)
    try:
        _require_owned_directory(os.fstat(child_fd), "private subdirectory")
        _claim_or_validate_marker(child_fd, category)
        os.fchmod(child_fd, 0o700)
    finally:
        os.close(child_fd)
    return parent / name


def open_app_directory(path: Path, category: str) -> int:
    """Open a marked directory and validate its ownership through its descriptor."""

    directory_fd = _open_directory(_absolute_path(path))
    try:
        _require_owned_directory(os.fstat(directory_fd), "private storage directory")
        _validate_marker(directory_fd, category)
        return directory_fd
    except Exception:
        os.close(directory_fd)
        raise


def open_private_file(
    path: Path,
    flags: int,
    *,
    category: str,
    mode: int = 0o600,
) -> int:
    """Open a private regular file without following links and validate its inode."""

    _require_nofollow()
    absolute_path = _absolute_path(path)
    parent_fd = open_app_directory(absolute_path.parent, category)
    try:
        try:
            fd = os.open(
                absolute_path.name,
                flags | _NOFOLLOW | _CLOEXEC,
                mode,
                dir_fd=parent_fd,
            )
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError("private storage file must not be a symlink") from exc
            raise
        try:
            descriptor_metadata = os.fstat(fd)
            if not stat.S_ISREG(descriptor_metadata.st_mode):
                raise ValueError("private storage file must be a regular file")
            if hasattr(os, "getuid") and descriptor_metadata.st_uid != os.getuid():
                raise PermissionError("private storage file must be owned by the current user")
            path_metadata = os.stat(
                absolute_path.name,
                dir_fd=parent_fd,
                follow_symlinks=False,
            )
            if (
                descriptor_metadata.st_dev,
                descriptor_metadata.st_ino,
            ) != (path_metadata.st_dev, path_metadata.st_ino):
                raise RuntimeError("private storage file changed during validation")
            os.fchmod(fd, mode)
            return fd
        except Exception:
            os.close(fd)
            raise
    finally:
        os.close(parent_fd)


def migrate_legacy_sqlite(
    requested_path: Path,
    destination_path: Path,
    *,
    category: str,
) -> None:
    """Copy a safe legacy SQLite DB into private storage without altering the source."""

    legacy_path = _absolute_path(requested_path)
    destination_path = _absolute_path(destination_path)
    if _lexists(destination_path):
        return
    if not _lexists(legacy_path):
        fd = open_private_file(
            destination_path,
            os.O_RDWR | os.O_CREAT | os.O_EXCL,
            category=category,
        )
        os.close(fd)
        return

    legacy_files = [(legacy_path, _open_legacy_regular_file(legacy_path))]
    try:
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{legacy_path}{suffix}")
            if _lexists(sidecar):
                legacy_files.append((sidecar, _open_legacy_regular_file(sidecar)))
    except Exception:
        for _, fd in legacy_files:
            os.close(fd)
        raise
    destination_fd: int | None = None
    try:
        destination_fd = open_private_file(
            destination_path,
            os.O_RDWR | os.O_CREAT | os.O_EXCL,
            category=category,
        )
        os.close(destination_fd)
        destination_fd = None
        source_uri = f"file:{quote(str(legacy_path), safe='/')}?mode=ro"
        with sqlite3.connect(source_uri, uri=True) as source:
            for legacy_file, legacy_fd in legacy_files:
                _validate_legacy_descriptor(legacy_fd, legacy_file)
            with sqlite3.connect(destination_path) as destination:
                source.backup(destination)
            for legacy_file, legacy_fd in legacy_files:
                _validate_legacy_descriptor(legacy_fd, legacy_file)
    except Exception:
        if destination_fd is not None:
            os.close(destination_fd)
        _unlink_private_file(destination_path, category=category)
        raise
    finally:
        for _, legacy_fd in legacy_files:
            os.close(legacy_fd)


def secure_private_file(path: Path, *, category: str) -> None:
    """Validate and tighten an existing private file, ignoring only absence."""

    try:
        fd = open_private_file(path, os.O_RDWR, category=category)
    except FileNotFoundError:
        return
    os.close(fd)


@asynccontextmanager
async def private_sqlite_checkpointer(path: Path) -> AsyncIterator[Any]:
    """Open a privately owned checkpoint DB without callable deserialization."""

    checkpoint_path = _prepare_checkpoint_path(path)
    connection = await aiosqlite.connect(str(checkpoint_path), timeout=30)
    # Human approval binds to this store, so a transient writer collision must
    # wait like every other private store instead of failing the candidate.
    await connection.execute("PRAGMA busy_timeout = 30000")
    secure_private_file(checkpoint_path, category="checkpoints")

    serializer = JsonPlusSerializer(
        pickle_fallback=False,
        allowed_json_modules=None,
        allowed_msgpack_modules=None,
    )
    checkpointer = AsyncSqliteSaver(connection, serde=serializer)
    try:
        _secure_checkpoint_files(checkpoint_path)
        yield checkpointer
    finally:
        await connection.close()
        _secure_checkpoint_files(checkpoint_path)


def _prepare_checkpoint_path(path: Path) -> Path:
    requested = _absolute_path(path)
    checkpoint_path = dedicated_storage_path(requested, "checkpoints")
    ensure_dedicated_storage_directory(requested.parent, "checkpoints")
    migrate_legacy_sqlite(
        requested,
        checkpoint_path,
        category="checkpoints",
    )
    _secure_checkpoint_files(checkpoint_path)
    return checkpoint_path


def _secure_checkpoint_files(path: Path) -> None:
    secure_private_file(path, category="checkpoints")
    secure_private_file(Path(f"{path}-wal"), category="checkpoints")
    secure_private_file(Path(f"{path}-shm"), category="checkpoints")


def _absolute_path(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path.expanduser())))


def _normalize_category(category: str) -> str:
    if not category or not all(character.isalnum() or character == "-" for character in category):
        raise ValueError("private storage category is unsafe")
    return category


def _require_nofollow() -> None:
    if not _NOFOLLOW:
        raise RuntimeError("O_NOFOLLOW support is required for private storage")


def _open_or_create_storage_base(path: Path) -> int:
    """Open an existing base untouched, or create one marked app-owned base."""

    absolute_path = _absolute_path(path)
    try:
        return _open_directory(absolute_path)
    except FileNotFoundError:
        parent_fd = _open_directory(absolute_path.parent)
        try:
            try:
                os.mkdir(absolute_path.name, mode=0o700, dir_fd=parent_fd)
            except FileExistsError:
                pass
            base_fd = _open_child_directory(parent_fd, absolute_path.name)
        finally:
            os.close(parent_fd)
        try:
            _require_owned_directory(os.fstat(base_fd), "private storage base")
            _claim_or_validate_marker(base_fd, "storage-root")
            os.fchmod(base_fd, 0o700)
            return base_fd
        except Exception:
            os.close(base_fd)
            raise


def _open_directory(path: Path) -> int:
    """Walk from the filesystem root using directory descriptors and no symlinks."""

    _require_nofollow()
    absolute_path = _absolute_path(path)
    if not absolute_path.is_absolute():
        raise ValueError("private storage directory must be absolute")
    current_fd = os.open(
        absolute_path.anchor,
        os.O_RDONLY | _DIRECTORY | _CLOEXEC,
    )
    try:
        for part in absolute_path.parts[1:]:
            next_fd = _open_child_directory(current_fd, part)
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except Exception:
        os.close(current_fd)
        raise


def _open_child_directory(parent_fd: int, name: str) -> int:
    try:
        return os.open(
            name,
            os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC,
            dir_fd=parent_fd,
        )
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("private storage path must not contain a symlink") from exc
        raise


def _claim_or_validate_marker(directory_fd: int, category: str) -> None:
    expected = _marker_payload(category)
    try:
        marker_fd = os.open(
            APP_MARKER_NAME,
            os.O_RDONLY | _NOFOLLOW | _CLOEXEC,
            dir_fd=directory_fd,
        )
    except FileNotFoundError:
        if os.listdir(directory_fd):
            raise PermissionError("unmarked private storage directory is not empty")
        marker_fd = os.open(
            APP_MARKER_NAME,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC,
            0o600,
            dir_fd=directory_fd,
        )
        try:
            os.write(marker_fd, expected)
            os.fsync(marker_fd)
        finally:
            os.close(marker_fd)
        return
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("private storage marker must not be a symlink") from exc
        raise
    try:
        _validate_marker_descriptor(marker_fd, expected)
    finally:
        os.close(marker_fd)


def _validate_marker(directory_fd: int, category: str) -> None:
    try:
        marker_fd = os.open(
            APP_MARKER_NAME,
            os.O_RDONLY | _NOFOLLOW | _CLOEXEC,
            dir_fd=directory_fd,
        )
    except FileNotFoundError as exc:
        raise PermissionError("private storage directory is missing its app marker") from exc
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("private storage marker must not be a symlink") from exc
        raise
    try:
        _validate_marker_descriptor(marker_fd, _marker_payload(category))
    finally:
        os.close(marker_fd)


def _validate_marker_descriptor(marker_fd: int, expected: bytes) -> None:
    metadata = os.fstat(marker_fd)
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("private storage marker must be a regular file")
    if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
        raise PermissionError("private storage marker must be owned by the current user")
    if os.read(marker_fd, len(expected) + 1) != expected:
        raise PermissionError("private storage marker does not match this application")
    os.fchmod(marker_fd, 0o600)


def _marker_payload(category: str) -> bytes:
    return f"alcaraz-attack-pipeline:{_normalize_category(category)}:v1\n".encode("ascii")


def _require_owned_directory(metadata: os.stat_result, label: str) -> None:
    if not stat.S_ISDIR(metadata.st_mode):
        raise ValueError(f"{label} must be a directory")
    if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
        raise PermissionError(f"{label} must be owned by the current user")


def _open_legacy_regular_file(path: Path) -> int:
    _require_nofollow()
    parent_fd = _open_directory(path.parent)
    try:
        try:
            fd = os.open(
                path.name,
                os.O_RDONLY | _NOFOLLOW | _CLOEXEC,
                dir_fd=parent_fd,
            )
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError("private storage path must not use a symlink") from exc
            raise
        try:
            _validate_legacy_descriptor(fd, path, parent_fd=parent_fd)
            return fd
        except Exception:
            os.close(fd)
            raise
    finally:
        os.close(parent_fd)


def _validate_legacy_descriptor(
    fd: int,
    path: Path,
    *,
    parent_fd: int | None = None,
) -> None:
    owned_parent_fd = parent_fd is None
    if parent_fd is None:
        parent_fd = _open_directory(path.parent)
    try:
        descriptor_metadata = os.fstat(fd)
        if not stat.S_ISREG(descriptor_metadata.st_mode):
            raise ValueError("legacy SQLite path must be a regular file")
        if hasattr(os, "getuid") and descriptor_metadata.st_uid != os.getuid():
            raise PermissionError("legacy SQLite file must be owned by the current user")
        path_metadata = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if (
            descriptor_metadata.st_dev,
            descriptor_metadata.st_ino,
        ) != (path_metadata.st_dev, path_metadata.st_ino):
            raise RuntimeError("legacy SQLite file changed during migration")
    finally:
        if owned_parent_fd:
            os.close(parent_fd)


def _unlink_private_file(path: Path, *, category: str) -> None:
    parent_fd = open_app_directory(path.parent, category)
    try:
        try:
            metadata = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError("refusing to unlink a non-regular private storage entry")
        os.unlink(path.name, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)


def _lexists(path: Path) -> bool:
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True
