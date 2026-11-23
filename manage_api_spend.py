"""Read-only view of the Claude API spending ledger.

    .venv/bin/python manage_api_spend.py status

Reports month-to-date spend (settled cost plus reservations nobody settled),
live reservations, what is left of the monthly budget, and a straight-line
projection to month end. Months and days are UTC. It never writes the ledger.
"""

from __future__ import annotations

import argparse
import json
import sys

from config import get_settings
from services.api_spend import ApiSpendBlocked, read_status


def status_payload(settings) -> dict[str, object]:
    status = read_status(settings)
    if status is None:
        return {
            "ledger": str(settings.anthropic_spend_ledger_path),
            "ledger_exists": False,
            "monthly_budget_usd": format(settings.anthropic_monthly_budget_usd, "f"),
            "daily_budget_usd": format(settings.anthropic_daily_budget_usd, "f"),
            "run_budget_usd": format(settings.anthropic_run_budget_usd, "f"),
            "spent_usd": "0",
        }
    return {
        "ledger": str(settings.anthropic_spend_ledger_path),
        "ledger_exists": True,
        **status.as_dict(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["status"])
    parser.parse_args(argv)
    settings = get_settings()
    try:
        payload = status_payload(settings)
    except ApiSpendBlocked as exc:
        print(json.dumps({"error": str(exc)}, indent=2))
        return 1
    payload["llm_provider"] = settings.llm_provider
    payload["source_vision_provider"] = settings.source_vision_provider
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
