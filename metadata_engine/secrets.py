"""Read the YouTube API key without printing, logging, or exporting it.

The Anthropic key is not read here: Claude calls go through the pipeline's
adapter, which takes it from the pipeline's key store (the Keychain on macOS,
the systemd credential on Linux).
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import dotenv_values

YOUTUBE_KEY_NAME = "YOUTUBE_API_KEY"


class MissingSecretError(RuntimeError):
    """A required key is in neither the environment nor the dotenv file."""


def read_secret(name: str, *, env_file: Path | None = Path(".env")) -> str | None:
    """Return the key from the environment, else from the gitignored ``.env``."""

    value = os.environ.get(name, "").strip()
    if value:
        return value
    if env_file is not None and env_file.is_file():
        value = (dotenv_values(env_file).get(name) or "").strip()
        if value:
            return value
    return None


def require_secret(name: str, *, env_file: Path | None = Path(".env")) -> str:
    value = read_secret(name, env_file=env_file)
    if value is None:
        raise MissingSecretError(f"{name} is not set in the environment or .env")
    return value
