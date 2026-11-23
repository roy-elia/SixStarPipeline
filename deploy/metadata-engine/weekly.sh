#!/usr/bin/env bash
# Weekly metadata engine job: collect, then analyze only if collect succeeded.
# Run from the project root so config/sources.yaml, .env and runs/ resolve.
set -euo pipefail
cd "${PROJECT_ROOT:-$(dirname "$0")/../..}"
PY="${PYTHON:-.venv/bin/python}"
"$PY" -m metadata_engine collect && "$PY" -m metadata_engine analyze
