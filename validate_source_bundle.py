"""Validate a creator source bundle without modifying rights or runtime state."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Sequence

from services.source_onboarding import SourceOnboardingBundle, validate_source_bundle


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    args = parser.parse_args(argv)
    path = args.bundle.expanduser().resolve()
    payload = json.loads(path.read_text(encoding="utf-8"))
    bundle = SourceOnboardingBundle.model_validate(payload)
    print(
        json.dumps(
            validate_source_bundle(bundle, bundle_dir=path.parent),
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
