"""Render the pipeline unit, or its environment, for the providers in .env.

Run as the service user from the project root, so .env is read the same way
the service reads it. Prints only provider-derived unit text, never a secret.

    render_unit.py needs
    render_unit.py unit --template T --user U --group G --home H
    render_unit.py environment --home H
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from config import get_settings  # noqa: E402
from services.systemd_unit import (  # noqa: E402
    render_pipeline_unit,
    service_environment,
    unit_needs,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("needs")
    unit = commands.add_parser("unit")
    unit.add_argument("--template", type=Path, required=True)
    unit.add_argument("--user", required=True)
    unit.add_argument("--group", required=True)
    unit.add_argument("--home", required=True)
    environment = commands.add_parser("environment")
    environment.add_argument("--home", required=True)
    args = parser.parse_args(argv)

    needs = unit_needs(get_settings())
    if args.command == "needs":
        print(json.dumps(needs.as_dict(), sort_keys=True))
    elif args.command == "unit":
        sys.stdout.write(
            render_pipeline_unit(
                args.template.read_text(encoding="utf-8"),
                needs,
                project_root=str(PROJECT_ROOT),
                user=args.user,
                group=args.group,
                home=args.home,
            )
        )
    else:
        for name, value in service_environment(
            needs, project_root=str(PROJECT_ROOT), home=args.home
        ):
            print(f"{name}={value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
