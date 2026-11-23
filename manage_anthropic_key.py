"""Check, store, or remove the pipeline's Anthropic API key.

    .venv/bin/python manage_anthropic_key.py status   # present/absent, last 4 only
    .venv/bin/python manage_anthropic_key.py set      # prints the command to run yourself
    .venv/bin/python manage_anthropic_key.py delete

macOS keeps the key in the login Keychain. Linux keeps it as a systemd
credential encrypted with this host's key in /etc/credstore.encrypted/, which
only alcaraz-attack-pipeline.service (and run-with-anthropic-key.sh) can read.

``set`` never takes the key. It prints a command for the operator to run in
their own terminal, which prompts for the key so it never reaches argv, a shell
variable, shell history or the screen.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import stat
import subprocess
import sys
from pathlib import Path
from typing import Callable

from services.anthropic_key import (
    CREDENTIAL_NAME,
    CREDSTORE_PATH,
    KEYCHAIN_ACCOUNT,
    KEYCHAIN_SERVICE,
    SET_COMMAND,
    SYSTEMD_DELETE_COMMAND,
    SYSTEMD_SET_COMMAND,
    KeyBackend,
    KeyStoreUnavailable,
    default_backend,
    key_suffix,
)
from services.systemd_unit import CREDENTIAL_DIRECTIVE, PIPELINE_UNIT

_KEY_ADVICE = (
    "Use a dedicated key from a workspace with a monthly spend limit at or below "
    "$100. Never paste the key into chat, a prompt, a file, or .env."
)
UnitReader = Callable[[str], str | None]


def _systemctl_cat(unit: str) -> str | None:
    try:
        result = subprocess.run(
            ["systemctl", "cat", unit],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def _systemctl_active(unit: str) -> str:
    try:
        result = subprocess.run(
            ["systemctl", "is-active", unit],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    return result.stdout.strip() or "unknown"


def _blob_status(path: Path) -> dict[str, object]:
    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        return {"exists": False}
    except PermissionError:
        return {
            "exists": "unknown",
            "detail": f"{path.parent} is root-only; run this with sudo to inspect it",
        }
    secure = (
        stat.S_ISREG(metadata.st_mode)
        and metadata.st_uid == 0
        and metadata.st_gid == 0
        and stat.S_IMODE(metadata.st_mode) == 0o600
    )
    return {
        "exists": True,
        "root_owned_0600": secure,
        "mode": format(stat.S_IMODE(metadata.st_mode), "04o"),
    }


def _running_credential(unit: str) -> bool | str:
    try:
        os.stat(Path("/run/credentials") / unit / CREDENTIAL_NAME)
    except FileNotFoundError:
        return False
    except PermissionError:
        return "unknown (needs sudo)"
    return True


def linux_status(
    backend: KeyBackend,
    *,
    credstore: Path = Path(CREDSTORE_PATH),
    unit: str = PIPELINE_UNIT,
    unit_reader: UnitReader = _systemctl_cat,
    active_reader: Callable[[str], str] = _systemctl_active,
    running_reader: Callable[[str], bool | str] = _running_credential,
    environ: dict[str, str] | None = None,
) -> dict[str, object]:
    """What can be known without ever printing the key."""

    source = os.environ if environ is None else environ
    unit_text = unit_reader(unit)
    payload: dict[str, object] = {
        "backend": "systemd-credentials",
        "credstore": str(credstore),
        "blob": _blob_status(credstore),
        "service": {
            "unit": unit,
            "active": active_reader(unit),
            "loads_credential": (
                None if unit_text is None else CREDENTIAL_DIRECTIVE in unit_text.splitlines()
            ),
            "credential_present_in_running_unit": running_reader(unit),
        },
    }
    if source.get("CREDENTIALS_DIRECTORY"):
        key = backend.read()
        payload["readable_here"] = key is not None
        if key is not None:
            payload["last4"] = key_suffix(key)
    else:
        payload["readable_here"] = (
            "not inside a credential-loading unit; for the last four characters run: "
            "sudo deploy/oracle-free/run-with-anthropic-key.sh "
            ".venv/bin/python manage_anthropic_key.py status"
        )
    return payload


def run(
    command: str,
    backend: KeyBackend | None = None,
    *,
    system: str | None = None,
) -> tuple[int, dict[str, object]]:
    system = system or platform.system()
    if command == "set":
        if system == "Linux":
            return 0, {
                "run_this_yourself_over_ssh": SYSTEMD_SET_COMMAND,
                "note": (
                    "systemd-ask-password prompts without echo and pipes the key "
                    "straight into systemd-creds, which encrypts it with this host's "
                    "key. Then restart the service or rerun the installer. "
                    + _KEY_ADVICE
                ),
            }
        return 0, {
            "run_this_yourself": SET_COMMAND,
            "note": "security prompts for the key twice. " + _KEY_ADVICE,
        }
    if command == "delete" and system == "Linux":
        return 0, {"run_this_yourself_over_ssh": SYSTEMD_DELETE_COMMAND}
    store = backend or default_backend()
    try:
        if command == "status":
            if system == "Linux":
                return 0, linux_status(store)
            key = store.read()
            payload: dict[str, object] = {
                "service": KEYCHAIN_SERVICE,
                "account": KEYCHAIN_ACCOUNT,
                "present": key is not None,
            }
            if key is not None:
                payload["last4"] = key_suffix(key)
            return 0, payload
        if command == "delete":
            return 0, {"deleted": store.delete()}
    except KeyStoreUnavailable as exc:
        return 1, {"error": str(exc)}
    raise ValueError(f"unknown command {command!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["status", "set", "delete"])
    args = parser.parse_args(argv)
    code, payload = run(args.command)
    print(json.dumps(payload, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
