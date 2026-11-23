"""Create and validate authenticated encrypted backups of private pipeline state."""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import platform
import shutil
import sqlite3
import stat
import sys
import tarfile
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Sequence
from urllib.parse import quote

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


MAGIC = b"AAPSTATE1\x00"
FORMAT_VERSION = 1
KEY_BYTES = 32
NONCE_BYTES = 12
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
DEFAULT_KEY_PATH = (
    Path.home()
    / "Library"
    / "Application Support"
    / "AlcarazAttackPipeline"
    / "private-backup.key"
)
DEFAULT_OUTPUT_DIR = Path("runs/backups")
VERIFICATION_RECEIPT = ".last_verified.json"
_SQLITE_SUFFIXES = frozenset({".sqlite", ".sqlite3", ".db"})
# Small private JSON files that must travel with the state. The publisher-host
# record is what stops a restored copy from publishing beside the original.
_PRIVATE_JSON_STATE_NAMES = frozenset({"oauth_tokens.json", "publisher-host.json"})
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


@dataclass(frozen=True)
class BackupEntry:
    path: str
    size: int
    sha256: str
    kind: str
    integrity: str


def initialize_key(path: Path) -> bool:
    """Create one private random backup key; return false when it already exists."""

    key_path = _absolute_path(path)
    _ensure_private_directory(key_path.parent)
    if key_path.exists():
        load_key(key_path)
        return False
    if key_path.is_symlink():
        raise ValueError("backup key path must not be a symlink")

    payload = base64.urlsafe_b64encode(os.urandom(KEY_BYTES)) + b"\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC
    fd = os.open(key_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        _write_all(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    return True


def load_key(path: Path) -> bytes:
    """Load and validate a private 256-bit backup key."""

    key_path = _absolute_path(path)
    metadata = os.lstat(key_path)
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("backup key must be a regular file")
    if metadata.st_mode & 0o077:
        raise PermissionError("backup key permissions must be 0600")
    if hasattr(os, "getuid") and metadata.st_uid != os.getuid():
        raise PermissionError("backup key must be owned by the current user")
    flags = os.O_RDONLY | _NOFOLLOW | _CLOEXEC
    fd = os.open(key_path, flags)
    try:
        payload = os.read(fd, 1024).strip()
    finally:
        os.close(fd)
    try:
        key = base64.urlsafe_b64decode(payload)
    except Exception as exc:
        raise ValueError("backup key is not valid base64") from exc
    if len(key) != KEY_BYTES:
        raise ValueError("backup key must decode to 32 bytes")
    return key


def discover_state_files(project_root: Path) -> list[Path]:
    """Find bounded state files without following links or collecting media."""

    root = _absolute_path(project_root)
    candidates: set[Path] = {
        root / ".env",
        root / ".langgraph_checkpoints.sqlite",
    }
    runs_dir = root / "runs"
    if runs_dir.exists():
        for path in runs_dir.rglob("*"):
            if (
                path.name in _PRIVATE_JSON_STATE_NAMES
                or path.suffix.lower() in _SQLITE_SUFFIXES
            ):
                candidates.add(path)
    for private_dir in root.glob(".alcaraz-attack-pipeline-*"):
        if private_dir.is_symlink():
            raise ValueError("private state directory must not be a symlink")
        if private_dir.is_dir():
            for path in private_dir.rglob("*"):
                if path.suffix.lower() in _SQLITE_SUFFIXES:
                    candidates.add(path)

    discovered: list[Path] = []
    for path in sorted(candidates):
        try:
            metadata = os.lstat(path)
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(metadata.st_mode):
            raise ValueError(f"private state file must not be a symlink: {path}")
        if not stat.S_ISREG(metadata.st_mode):
            continue
        try:
            path.relative_to(root)
            # A symlinked directory inside runs/ (to /run/credentials, say)
            # passes the textual check above; the resolved path does not.
            # Credentials are bound to this host's key and never travel.
            Path(os.path.realpath(path)).relative_to(os.path.realpath(root))
        except ValueError as exc:
            raise ValueError("private state file escaped the project root") from exc
        discovered.append(path)
    return discovered


def create_backup(
    *,
    project_root: Path,
    key_path: Path,
    output_dir: Path,
    now: datetime | None = None,
) -> tuple[Path, dict[str, object]]:
    """Snapshot private files and write an authenticated AES-GCM archive."""

    root = _absolute_path(project_root)
    key = load_key(key_path)
    state_files = discover_state_files(root)
    if not state_files:
        raise ValueError("no private pipeline state files were found")

    output = _absolute_path(output_dir)
    _ensure_private_directory(output)
    _warn_when_key_travels_with_archives(_absolute_path(key_path), output, root)
    timestamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    filename = timestamp.strftime("alcaraz-state-%Y%m%dT%H%M%S.%fZ.aapbackup")
    destination = output / filename

    with tempfile.TemporaryDirectory(prefix="aap-backup-") as temporary:
        staging = Path(temporary)
        entries: list[BackupEntry] = []
        for source in state_files:
            relative = source.relative_to(root)
            archive_path = PurePosixPath("state", *relative.parts).as_posix()
            staged = staging / archive_path
            staged.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if source.suffix.lower() in _SQLITE_SUFFIXES:
                _snapshot_sqlite(source, staged)
                kind = "sqlite"
            else:
                _copy_regular_file(source, staged)
                kind = "file"
            entries.append(
                BackupEntry(
                    path=archive_path,
                    size=staged.stat().st_size,
                    sha256=_sha256_file(staged),
                    kind=kind,
                    integrity=("quick_check:ok" if kind == "sqlite" else "sha256"),
                )
            )

        dependency_files = {}
        for name in ("pyproject.toml", "requirements.txt", "package-lock.json"):
            candidate = root / name
            if candidate.is_file() and not candidate.is_symlink():
                dependency_files[name] = _sha256_file(candidate)
        manifest: dict[str, object] = {
            "format_version": FORMAT_VERSION,
            "created_at": timestamp.isoformat(),
            "consistency": "per_file",
            "machine_restore": {
                "python": platform.python_version(),
                "sqlite": sqlite3.sqlite_version,
                "system": platform.system(),
                "release": platform.release(),
                "machine": platform.machine(),
                "dependency_file_sha256": dependency_files,
            },
            "excluded_by_design": [
                "backup encryption key",
                "rendered and downloaded media",
                "application logs without durable state",
                "model weights and caches",
            ],
            "entries": [asdict(entry) for entry in entries],
        }
        manifest_bytes = json.dumps(
            manifest,
            indent=2,
            sort_keys=True,
        ).encode("utf-8")
        plain_archive = staging / "state.tar.gz"
        _write_tar_archive(plain_archive, staging, entries, manifest_bytes)
        if plain_archive.stat().st_size > MAX_ARCHIVE_BYTES:
            raise ValueError("private state archive exceeds the safety limit")

        plaintext = plain_archive.read_bytes()
        nonce = os.urandom(NONCE_BYTES)
        encrypted = AESGCM(key).encrypt(nonce, plaintext, MAGIC)
        _write_private_file(destination, MAGIC + nonce + encrypted)
    return destination, manifest


def verify_backup(path: Path, key_path: Path) -> dict[str, object]:
    """Authenticate an archive and verify every manifest checksum."""

    archive_bytes = _decrypt_backup(path, load_key(key_path))
    manifest, payloads = _read_tar_archive(archive_bytes)
    _verify_manifest(manifest, payloads)
    return manifest


def extract_backup(path: Path, key_path: Path, output_dir: Path) -> dict[str, object]:
    """Verify and extract state into a new private directory without overwrites."""

    archive_bytes = _decrypt_backup(path, load_key(key_path))
    manifest, payloads = _read_tar_archive(archive_bytes)
    entries = _verify_manifest(manifest, payloads)

    destination = _absolute_path(output_dir)
    if destination.exists():
        raise FileExistsError("restore output directory already exists")
    destination.mkdir(parents=True, mode=0o700)
    os.chmod(destination, 0o700)
    try:
        for entry in entries:
            archive_path = PurePosixPath(entry["path"])
            relative = _state_relative_path(archive_path)
            target = destination.joinpath(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            _write_private_file(target, payloads[archive_path.as_posix()])
            if entry.get("kind") == "sqlite":
                _verify_restored_sqlite(target)
        _write_private_file(
            destination / "manifest.json",
            json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8"),
        )
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    return manifest


def run_recovery_drill(path: Path, key_path: Path) -> dict[str, object]:
    """Verify and restore one archive into a disposable isolated directory."""

    backup = _absolute_path(path)
    with tempfile.TemporaryDirectory(prefix="aap-recovery-drill-") as temporary:
        restore_dir = Path(temporary) / "restored"
        manifest = extract_backup(backup, key_path, restore_dir)
        expected = manifest.get("entries")
        if not isinstance(expected, list):
            raise ValueError("recovery drill manifest has no entries")
        expected_count = len(expected)
        restored_targets = []
        for entry in expected:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                raise ValueError("recovery drill manifest entry is invalid")
            relative = _state_relative_path(PurePosixPath(entry["path"]))
            restored_targets.append(restore_dir.joinpath(*relative.parts))
        if (
            not (restore_dir / "manifest.json").is_file()
            or any(not target.is_file() for target in restored_targets)
        ):
            raise ValueError("recovery drill did not restore every manifest entry")
    _write_verification_receipt(backup, action="drill", manifest=manifest)
    return {
        "backup": str(backup),
        "entries": expected_count,
        "verified": True,
        "restored": True,
    }


def prune_verified_backups(
    output_dir: Path,
    key_path: Path,
    *,
    keep_latest: int = 8,
    minimum_age_days: int = 90,
    apply: bool = False,
    now: datetime | None = None,
) -> dict[str, object]:
    """Select old archives and delete only copies authenticated immediately before use."""

    if keep_latest < 1:
        raise ValueError("keep_latest must be at least one")
    if minimum_age_days < 1:
        raise ValueError("minimum_age_days must be at least one")
    directory = _absolute_path(output_dir)
    if not directory.exists():
        return {"candidates": [], "deleted": [], "apply": apply}
    archives = sorted(
        (
            path
            for path in directory.glob("*.aapbackup")
            if path.is_file() and not path.is_symlink()
        ),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    cutoff = (now or datetime.now(timezone.utc)).astimezone(timezone.utc) - timedelta(
        days=minimum_age_days
    )
    candidates: list[Path] = []
    for path in archives[keep_latest:]:
        modified = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
        if modified > cutoff:
            continue
        verify_backup(path, key_path)
        candidates.append(path)
    deleted: list[str] = []
    if apply:
        for path in candidates:
            path.unlink()
            deleted.append(path.name)
    return {
        "candidates": [path.name for path in candidates],
        "deleted": deleted,
        "apply": apply,
        "kept": len(archives) - len(deleted),
    }


def _latest_backup(output_dir: Path) -> Path:
    directory = _absolute_path(output_dir)
    candidates = sorted(
        (
            path
            for path in directory.glob("*.aapbackup")
            if path.is_file() and not path.is_symlink()
        ),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        raise FileNotFoundError("no backup archive was found")
    return candidates[0]


def _warn_when_key_travels_with_archives(
    key_path: Path,
    output_dir: Path,
    project_root: Path,
) -> None:
    """Warn when copying one project directory would carry key and ciphertext."""

    shared = Path(os.path.commonpath((key_path, output_dir)))
    if shared != project_root and project_root not in shared.parents:
        return
    print(
        json.dumps(
            {
                "warning": "backup_key_stored_with_archives",
                "key_file": str(key_path),
                "output_dir": str(output_dir),
                "action": "copy only the .aapbackup file off-device",
            }
        ),
        file=sys.stderr,
    )


def _snapshot_sqlite(source: Path, destination: Path) -> None:
    source_uri = f"file:{quote(str(source), safe='/')}?mode=ro"
    try:
        with sqlite3.connect(source_uri, uri=True, timeout=30) as source_connection:
            with sqlite3.connect(destination) as destination_connection:
                source_connection.backup(destination_connection)
                result = destination_connection.execute("PRAGMA quick_check").fetchone()
    except sqlite3.Error as exc:
        raise ValueError(f"could not snapshot SQLite state: {source.name}") from exc
    if result != ("ok",):
        raise ValueError(f"SQLite snapshot failed integrity check: {source.name}")
    os.chmod(destination, 0o600)


def _verify_restored_sqlite(path: Path) -> None:
    """Run a full integrity check before a restored database is accepted."""

    uri = f"file:{quote(str(path), safe='/')}?mode=ro"
    try:
        with sqlite3.connect(uri, uri=True, timeout=30) as connection:
            result = connection.execute("PRAGMA integrity_check").fetchone()
    except sqlite3.Error as exc:
        raise ValueError(f"restored SQLite state is unreadable: {path.name}") from exc
    if result != ("ok",):
        raise ValueError(f"restored SQLite state failed integrity check: {path.name}")


def _copy_regular_file(source: Path, destination: Path) -> None:
    metadata = os.lstat(source)
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("private state source must be a regular file")
    with source.open("rb") as source_handle:
        _write_private_file(destination, source_handle.read())


def _write_tar_archive(
    destination: Path,
    staging: Path,
    entries: list[BackupEntry],
    manifest_bytes: bytes,
) -> None:
    with tarfile.open(destination, "w:gz", format=tarfile.PAX_FORMAT) as archive:
        _add_tar_bytes(archive, "manifest.json", manifest_bytes)
        for entry in entries:
            with (staging / entry.path).open("rb") as handle:
                info = _tar_info(entry.path, entry.size)
                archive.addfile(info, handle)
    os.chmod(destination, 0o600)


def _add_tar_bytes(archive: tarfile.TarFile, name: str, payload: bytes) -> None:
    archive.addfile(_tar_info(name, len(payload)), io.BytesIO(payload))


def _tar_info(name: str, size: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.size = size
    info.mode = 0o600
    info.mtime = 0
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    return info


def _decrypt_backup(path: Path, key: bytes) -> bytes:
    backup_path = _absolute_path(path)
    metadata = os.lstat(backup_path)
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("backup must be a regular file")
    payload = backup_path.read_bytes()
    minimum = len(MAGIC) + NONCE_BYTES + 16
    if len(payload) < minimum or not payload.startswith(MAGIC):
        raise ValueError("backup header is invalid")
    nonce_start = len(MAGIC)
    nonce = payload[nonce_start : nonce_start + NONCE_BYTES]
    ciphertext = payload[nonce_start + NONCE_BYTES :]
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, MAGIC)
    except InvalidTag as exc:
        raise ValueError("backup authentication failed") from exc
    if len(plaintext) > MAX_ARCHIVE_BYTES:
        raise ValueError("decrypted archive exceeds the safety limit")
    return plaintext


def _read_tar_archive(
    archive_bytes: bytes,
) -> tuple[dict[str, object], dict[str, bytes]]:
    payloads: dict[str, bytes] = {}
    total_size = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
            for member in archive.getmembers():
                if not member.isfile():
                    raise ValueError("backup contains a non-file archive member")
                safe_name = _safe_archive_name(member.name)
                if safe_name in payloads:
                    raise ValueError("backup contains duplicate archive members")
                total_size += member.size
                if total_size > MAX_ARCHIVE_BYTES:
                    raise ValueError("expanded archive exceeds the safety limit")
                handle = archive.extractfile(member)
                if handle is None:
                    raise ValueError("backup archive member could not be read")
                payloads[safe_name] = handle.read()
    except tarfile.TarError as exc:
        raise ValueError("backup archive is invalid") from exc

    manifest_payload = payloads.pop("manifest.json", None)
    if manifest_payload is None:
        raise ValueError("backup manifest is missing")
    try:
        manifest = json.loads(manifest_payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("backup manifest is invalid") from exc
    if not isinstance(manifest, dict):
        raise ValueError("backup manifest must be an object")
    return manifest, payloads


def _verify_manifest(
    manifest: dict[str, object],
    payloads: dict[str, bytes],
) -> list[dict[str, object]]:
    if manifest.get("format_version") != FORMAT_VERSION:
        raise ValueError("backup format version is unsupported")
    raw_entries = manifest.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise ValueError("backup manifest has no entries")

    entries: list[dict[str, object]] = []
    expected_paths: set[str] = set()
    for raw_entry in raw_entries:
        if not isinstance(raw_entry, dict):
            raise ValueError("backup manifest entry is invalid")
        path = raw_entry.get("path")
        size = raw_entry.get("size")
        sha256 = raw_entry.get("sha256")
        kind = raw_entry.get("kind")
        integrity = raw_entry.get("integrity")
        if (
            not isinstance(path, str)
            or not isinstance(size, int)
            or size < 0
            or not isinstance(sha256, str)
            or len(sha256) != 64
            or kind not in {"file", "sqlite"}
            or integrity
            not in (
                {None, "sha256", "quick_check:ok"}
                if kind == "sqlite"
                else {None, "sha256"}
            )
        ):
            raise ValueError("backup manifest entry fields are invalid")
        archive_path = _safe_archive_name(path)
        _state_relative_path(PurePosixPath(archive_path))
        if archive_path in expected_paths:
            raise ValueError("backup manifest contains duplicate paths")
        expected_paths.add(archive_path)
        payload = payloads.get(archive_path)
        if payload is None:
            raise ValueError("backup payload is missing")
        if len(payload) != size:
            raise ValueError("backup payload size does not match manifest")
        if hashlib.sha256(payload).hexdigest() != sha256:
            raise ValueError("backup payload checksum does not match manifest")
        entries.append(raw_entry)
    if set(payloads) != expected_paths:
        raise ValueError("backup contains unlisted payloads")
    return entries


def _safe_archive_name(name: str) -> str:
    path = PurePosixPath(name)
    if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts):
        raise ValueError("backup contains an unsafe archive path")
    return path.as_posix()


def _state_relative_path(path: PurePosixPath) -> PurePosixPath:
    if len(path.parts) < 2 or path.parts[0] != "state":
        raise ValueError("backup payload is outside the state directory")
    return PurePosixPath(*path.parts[1:])


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _absolute_path(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path.expanduser())))


def _ensure_private_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("private backup directory must be a real directory")
    os.chmod(path, 0o700)


def _write_private_file(path: Path, payload: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        _write_all(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_verification_receipt(
    backup: Path,
    *,
    action: str,
    manifest: dict[str, object],
) -> None:
    """Atomically leave a secret-free freshness receipt beside a verified archive."""

    directory = _absolute_path(backup).parent
    _ensure_private_directory(directory)
    payload = json.dumps(
        {
            "verified_at": datetime.now(timezone.utc).isoformat(),
            "archive_name": backup.name,
            "action": action,
            "manifest_created_at": manifest.get("created_at"),
        },
        sort_keys=True,
    ).encode("utf-8")
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{VERIFICATION_RECEIPT}.",
        dir=directory,
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        _write_all(descriptor, payload)
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        os.replace(temporary, directory / VERIFICATION_RECEIPT)
        (directory / VERIFICATION_RECEIPT).chmod(0o600)
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary.unlink(missing_ok=True)


def _write_all(fd: int, payload: bytes) -> None:
    offset = 0
    while offset < len(payload):
        written = os.write(fd, payload[offset:])
        if written <= 0:
            raise OSError("private file write did not make progress")
        offset += written


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Create and validate encrypted backups of private pipeline state."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_key = subparsers.add_parser("init-key", help="Create a private random backup key.")
    init_key.add_argument("--key-file", type=Path, default=DEFAULT_KEY_PATH)

    create = subparsers.add_parser("create", help="Create one authenticated backup.")
    create.add_argument("--project-root", type=Path, default=Path.cwd())
    create.add_argument("--key-file", type=Path, default=DEFAULT_KEY_PATH)
    create.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)

    verify = subparsers.add_parser("verify", help="Authenticate and verify one backup.")
    verify.add_argument("backup", type=Path)
    verify.add_argument("--key-file", type=Path, default=DEFAULT_KEY_PATH)

    extract = subparsers.add_parser(
        "extract",
        help="Verify and extract into a new directory without modifying live state.",
    )
    extract.add_argument("backup", type=Path)
    extract.add_argument("--key-file", type=Path, default=DEFAULT_KEY_PATH)
    extract.add_argument("--output-dir", type=Path, required=True)

    drill = subparsers.add_parser(
        "drill",
        help="Verify and restore the latest backup into disposable isolated storage.",
    )
    drill.add_argument("backup", type=Path, nargs="?")
    drill.add_argument("--backup-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    drill.add_argument("--key-file", type=Path, default=DEFAULT_KEY_PATH)

    prune = subparsers.add_parser(
        "prune",
        help="Verify old archives and optionally apply bounded retention cleanup.",
    )
    prune.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    prune.add_argument("--key-file", type=Path, default=DEFAULT_KEY_PATH)
    prune.add_argument("--keep-latest", type=int, default=8)
    prune.add_argument("--minimum-age-days", type=int, default=90)
    prune.add_argument("--apply", action="store_true")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        if args.command == "init-key":
            created = initialize_key(args.key_file)
            result: dict[str, object] = {
                "key_file": str(args.key_file),
                "created": created,
            }
        elif args.command == "create":
            backup, manifest = create_backup(
                project_root=args.project_root,
                key_path=args.key_file,
                output_dir=args.output_dir,
            )
            verified = bool(verify_backup(backup, args.key_file))
            if verified:
                _write_verification_receipt(
                    backup,
                    action="create",
                    manifest=manifest,
                )
            result = {
                "backup": str(backup),
                "entries": len(manifest["entries"]),
                "verified": verified,
            }
        elif args.command == "verify":
            manifest = verify_backup(args.backup, args.key_file)
            _write_verification_receipt(
                args.backup,
                action="verify",
                manifest=manifest,
            )
            result = {
                "backup": str(args.backup),
                "entries": len(manifest["entries"]),
                "verified": True,
            }
        elif args.command == "extract":
            manifest = extract_backup(args.backup, args.key_file, args.output_dir)
            _write_verification_receipt(
                args.backup,
                action="extract",
                manifest=manifest,
            )
            result = {
                "output_dir": str(args.output_dir),
                "entries": len(manifest["entries"]),
                "verified": True,
            }
        elif args.command == "drill":
            backup = args.backup or _latest_backup(args.backup_dir)
            result = run_recovery_drill(backup, args.key_file)
        else:
            result = prune_verified_backups(
                args.output_dir,
                args.key_file,
                keep_latest=args.keep_latest,
                minimum_age_days=args.minimum_age_days,
                apply=args.apply,
            )
    except (FileExistsError, OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    print(json.dumps({"ok": True, **result}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
