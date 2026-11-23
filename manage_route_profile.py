"""Validate and audit the pipeline's small operator-facing route profile."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from config import get_settings
from services.route_profiles import (
    audit_configuration,
    effective_route_profile,
    load_route_profile,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("validate", "effective", "audit"))
    parser.add_argument("profile", type=Path)
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    args = parser.parse_args(argv)
    try:
        profile = load_route_profile(args.profile)
        settings = get_settings()
        if args.command == "validate":
            result: object = {"valid": True, "profile_name": profile.profile_name}
        elif args.command == "effective":
            result = effective_route_profile(profile, settings)
        else:
            result = audit_configuration(
                profile,
                settings=settings,
                env_path=args.env_file,
                project_root=Path(__file__).resolve().parent,
            )
    except (OSError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    print(json.dumps({"ok": True, "result": result}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
