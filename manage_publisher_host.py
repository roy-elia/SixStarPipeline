"""Show, hand off, release, or claim the one machine allowed to publish.

Cutover: stop the old host's supervisor, run ``handoff`` there (it refuses
while a supervisor or pipeline still holds its lock, releases publishing, then
writes and verifies the encrypted backup), restore that backup on the new
host, then run ``claim`` on the new host.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from backup_private_state import (
    DEFAULT_KEY_PATH,
    DEFAULT_OUTPUT_DIR,
    _write_verification_receipt,
    create_backup,
    verify_backup,
)
from config import get_settings
from services.publisher_host import (
    PublisherHostError,
    PublisherHostRecord,
    claim,
    current_host_id,
    held_pipeline_locks,
    read_record,
    release,
)


def _record_summary(record: PublisherHostRecord) -> dict[str, object]:
    return {
        "status": record.status,
        "recorded_hostname": record.hostname,
        "recorded_at": record.recorded_at.isoformat(),
        "this_machine_publishes": (
            record.status == "active" and record.host_id == current_host_id()
        ),
    }


def _handoff(path: Path, *, key_file: Path, output_dir: Path) -> dict[str, object]:
    """Release this machine and take the backup the new host will restore."""

    held = held_pipeline_locks(path.parent)
    if held:
        raise PublisherHostError(
            "a supervisor or pipeline is still running (" + ", ".join(held) + "); "
            "stop it before handing off"
        )
    record = release(path)
    backup, manifest = create_backup(
        project_root=Path.cwd(),
        key_path=key_file,
        output_dir=output_dir,
    )
    if not verify_backup(backup, key_file):
        raise PublisherHostError(
            "publishing is released, but the backup did not verify; re-run handoff"
        )
    _write_verification_receipt(backup, action="create", manifest=manifest)
    return {**_record_summary(record), "backup": str(backup)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("status", "handoff", "release", "claim"))
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "claim although the old host was never released; only after "
            "confirming its supervisor is stopped"
        ),
    )
    parser.add_argument(
        "--confirm-host",
        help="with --force, the hostname of the machine you confirmed is stopped",
    )
    parser.add_argument("--key-file", type=Path, default=DEFAULT_KEY_PATH)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    args = parser.parse_args(argv)
    if (args.force or args.confirm_host) and args.command != "claim":
        parser.error("--force and --confirm-host only apply to claim")
    if args.confirm_host and not args.force:
        parser.error("--confirm-host requires --force")
    path = get_settings().publisher_host_record_path
    try:
        if args.command == "handoff":
            result = _handoff(path, key_file=args.key_file, output_dir=args.output_dir)
        elif args.command == "release":
            result = _record_summary(release(path))
        elif args.command == "claim":
            result = _record_summary(
                claim(path, force=args.force, confirm_host=args.confirm_host)
            )
        else:
            result = _record_summary(read_record(path))
    except (OSError, ValueError, PublisherHostError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
        return 1
    print(json.dumps({"ok": True, **result}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
