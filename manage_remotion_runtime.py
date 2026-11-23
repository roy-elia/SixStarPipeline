"""Check or reproducibly synchronize the production Remotion dependencies."""

from __future__ import annotations

import argparse
import json

from config import get_settings
from services.remotion_runtime import (
    RemotionRuntimeError,
    inspect_remotion_runtime,
    synchronize_remotion_runtime,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "sync"))
    args = parser.parse_args(argv)
    settings = get_settings()
    try:
        if args.command == "sync":
            report = synchronize_remotion_runtime(
                settings.remotion_project_dir,
                render_lock_path=settings.remotion_render_lock_path,
            )
        else:
            report = inspect_remotion_runtime(settings.remotion_project_dir)
            report.require_ready()
    except (OSError, RemotionRuntimeError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, sort_keys=True))
        return 1
    print(json.dumps({"ok": True, **report.as_dict()}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
