"""Run isolated pipeline fault-injection checks."""

from __future__ import annotations

import json

from services.resilience_drill import run_resilience_drill


def main() -> int:
    result = run_resilience_drill()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
