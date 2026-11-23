"""Record which single machine may publish from this pipeline state.

Moving the live route to another host copies tokens, ledgers and checkpoints.
If the old and new hosts both run, both can publish the same approved render.
Each machine's ``runs/`` is local, so nothing here can see the other host
directly; instead the record travels with the state:

- the laptop releases the record before the final backup, so it refuses to
  publish afterwards even if its supervisor is restarted by mistake;
- the restored copy on the new host names the released (or old) host, so the
  new host refuses to publish until an operator explicitly claims it.

The host identity is derived from the operating system, never from ``runs/``,
so restoring a backup cannot hand the old machine's identity to the new one.
Anything the guard cannot read or determine fails closed.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import socket
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from config import Settings


RECORD_VERSION = 1
_HOST_ID_NAMESPACE = "alcaraz-attack-pipeline-publisher-host-v1"
_LINUX_MACHINE_ID_PATHS = (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id"))
_IOREG_PATH = Path("/usr/sbin/ioreg")
_IOREG_TIMEOUT_SECONDS = 5.0
_IOPLATFORM_UUID = re.compile(r'"IOPlatformUUID"\s*=\s*"([0-9A-Fa-f-]{36})"')
_MAX_RECORD_BYTES = 4096


class PublisherHostError(RuntimeError):
    """This machine is not provably the one allowed to publish."""


class PublisherHostRecord(BaseModel):
    """The persisted, non-secret publisher ownership record."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = RECORD_VERSION
    status: Literal["active", "released"]
    host_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    hostname: str = Field(max_length=255)
    recorded_at: datetime

    @model_validator(mode="after")
    def _active_names_a_host(self) -> "PublisherHostRecord":
        if self.status == "active" and self.host_id is None:
            raise ValueError("an active publisher-host record must name a host")
        return self


def _machine_identifier() -> str | None:
    """Return a stable OS machine identifier, or None when there is none."""

    if sys.platform.startswith("linux"):
        for path in _LINUX_MACHINE_ID_PATHS:
            try:
                value = path.read_text(encoding="ascii").strip()
            except (OSError, UnicodeDecodeError):
                continue
            if re.fullmatch(r"[0-9a-f]{32}", value):
                return value
        return None
    if sys.platform == "darwin":
        try:
            completed = subprocess.run(
                [str(_IOREG_PATH), "-rd1", "-c", "IOPlatformExpertDevice"],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                timeout=_IOREG_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if completed.returncode != 0:
            return None
        match = _IOPLATFORM_UUID.search(
            completed.stdout.decode("utf-8", errors="replace")
        )
        return match.group(1).upper() if match else None
    return None


def current_host_id() -> str:
    """Return this machine's publisher identity, a digest of its OS machine id.

    The raw machine identifier is never stored; only a namespaced digest is.
    """

    machine_id = _machine_identifier()
    if machine_id is None:
        raise PublisherHostError("this machine's identity could not be determined")
    digest = hashlib.sha256(f"{_HOST_ID_NAMESPACE}:{machine_id}".encode("utf-8"))
    return digest.hexdigest()[:32]


def _current_hostname() -> str:
    return (socket.gethostname() or "unknown")[:255]


def read_record(path: Path) -> PublisherHostRecord:
    """Read the record without following links; any defect raises."""

    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        raise PublisherHostError("the publisher-host record is missing") from None
    except OSError:
        raise PublisherHostError("the publisher-host record is unreadable") from None
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise PublisherHostError("the publisher-host record is not a regular file")
    if metadata.st_size > _MAX_RECORD_BYTES:
        raise PublisherHostError("the publisher-host record is too large")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            payload = json.loads(handle.read(_MAX_RECORD_BYTES + 1))
        return PublisherHostRecord.model_validate(payload)
    except (OSError, UnicodeDecodeError, ValueError, ValidationError):
        raise PublisherHostError("the publisher-host record is unreadable") from None


def write_record(path: Path, record: PublisherHostRecord) -> None:
    """Atomically replace the record with a private 0600 file."""

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise PublisherHostError("the publisher-host record directory is a symlink")
    if path.is_symlink():
        raise PublisherHostError("the publisher-host record is not a regular file")
    temp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(record.model_dump_json())
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.replace(path)
        path.chmod(0o600)
    finally:
        temp_path.unlink(missing_ok=True)


def _new_record(
    status: Literal["active", "released"],
    host_id: str | None,
) -> PublisherHostRecord:
    return PublisherHostRecord(
        status=status,
        host_id=host_id,
        hostname=_current_hostname(),
        recorded_at=datetime.now(timezone.utc),
    )


def record_host_at_start(path: Path) -> str | None:
    """Claim a missing record for this machine; otherwise leave it untouched.

    Returns an operator warning when this machine is not the recorded
    publisher. The supervisor keeps running in that case, but publishing and
    live preflight refuse until the record is claimed deliberately.
    """

    try:
        host_id = current_host_id()
    except PublisherHostError as exc:
        return f"publisher-host guard: {exc}; live publishing will refuse"
    try:
        record = read_record(path)
    except PublisherHostError:
        if os.path.lexists(path):
            return (
                "publisher-host guard: the record is unreadable; live publishing "
                "will refuse until it is repaired or reclaimed"
            )
        write_record(path, _new_record("active", host_id))
        return None
    if record.status == "active" and record.host_id == host_id:
        return None
    return (
        "publisher-host guard: this machine is not the recorded publisher "
        f"({record.status}, last recorded on {record.hostname}); live publishing "
        "will refuse until manage_publisher_host.py claim is run here"
    )


def claim(
    path: Path,
    *,
    force: bool = False,
    confirm_host: str | None = None,
) -> PublisherHostRecord:
    """Make this machine the publisher.

    A released record, or this machine's own, is claimed directly; that is the
    normal cutover after the old host ran ``release``. Anything else means the
    old host was never released, so it needs ``force``:

    - a missing record (a backup taken without it, or never restored);
    - an unreadable record;
    - a record another machine still owns, where ``confirm_host`` must also
      repeat that machine's recorded hostname, so the operator states which
      machine they have confirmed is stopped.
    """

    host_id = current_host_id()
    try:
        record = read_record(path)
    except PublisherHostError as exc:
        if not force:
            raise PublisherHostError(
                f"{exc}; the old host was not released through the backup. "
                "Claim with --force only after confirming it is stopped"
            ) from None
        record = None
    if record is not None and record.status == "active" and record.host_id != host_id:
        if not force:
            raise PublisherHostError(
                f"the record is actively owned by {record.hostname}; release it "
                "there, or claim with --force --confirm-host "
                f"{record.hostname} after confirming it is stopped"
            )
        if confirm_host != record.hostname:
            raise PublisherHostError(
                f"--confirm-host must name the recorded owner ({record.hostname})"
            )
    claimed = _new_record("active", host_id)
    write_record(path, claimed)
    return claimed


def release(path: Path) -> PublisherHostRecord:
    """Give up publishing on this machine before handing state to another.

    Releasing an already released record is a no-op, so a handoff can be
    re-run after a failed backup. A missing record (an install that has not
    run a live cycle since the guard shipped) is written as released: that
    can only reduce who may publish. An unreadable record still refuses.
    """

    host_id = current_host_id()
    if not os.path.lexists(path):
        released = _new_record("released", None)
        write_record(path, released)
        return released
    record = read_record(path)
    if record.status == "released":
        return record
    if record.host_id != host_id:
        raise PublisherHostError("this machine does not own the publisher-host record")
    released = _new_record("released", None)
    write_record(path, released)
    return released


def held_pipeline_locks(runs_dir: Path) -> list[str]:
    """Return the supervisor and scheduler lock files a live process holds.

    Each lock is probed with a non-blocking flock and released at once. A
    lock that cannot be opened is reported as held, so a probe failure never
    reads as "nothing is running".
    """

    held: list[str] = []
    if not runs_dir.is_dir():
        return held
    candidates = sorted(
        {*runs_dir.glob("*supervisor.lock"), *runs_dir.glob("*scheduler.lock")}
    )
    for lock_path in candidates:
        try:
            fd = os.open(lock_path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            held.append(lock_path.name)
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            held.append(lock_path.name)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    return held


def verify_publisher_host(settings: Settings) -> bool:
    """Raise unless this machine may publish; return True when overridden.

    The override only covers a record that names another machine. A missing
    or unreadable record, or an undeterminable host, always refuses.
    """

    host_id = current_host_id()
    record = read_record(settings.publisher_host_record_path)
    if record.status == "active" and record.host_id == host_id:
        return False
    if settings.publisher_host_guard_override:
        return True
    if record.status == "released":
        raise PublisherHostError(
            f"publishing was released on {record.hostname}; claim this machine "
            "with manage_publisher_host.py claim"
        )
    raise PublisherHostError(
        f"the recorded publisher is another machine ({record.hostname})"
    )
