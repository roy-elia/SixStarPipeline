"""Shared fixtures that isolate tests from the ambient process environment."""

from __future__ import annotations

import pytest

from config import Settings, _DOCUMENTED_PASSTHROUGH_ENV_KEYS

_AMBIENT_ENV_KEYS = tuple(
    sorted(
        {name.upper() for name in Settings.model_fields}
        | set(_DOCUMENTED_PASSTHROUGH_ENV_KEYS)
    )
)


@pytest.fixture(autouse=True)
def isolate_ambient_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop settings-shaped variables so tests never read an operator's shell.

    ``Settings(..., _env_file=None)`` suppresses the dotenv file but pydantic
    still reads ``os.environ``, so any exported field name would otherwise
    silently override a default the test did not pass explicitly.
    """

    for key in _AMBIENT_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


TEST_MACHINE_ID = "0123456789abcdef0123456789abcdef"
# Settings-shaped variables conftest itself sets, always to a pytest temp path.
_DELIBERATE_TEST_ENV_KEYS = frozenset({"PUBLISHER_HOST_RECORD_PATH"})


@pytest.fixture(autouse=True)
def isolate_publisher_host_record(
    isolate_ambient_environment: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Point the publisher-host guard at a private record this test machine owns.

    Without this, every live-publisher test would read or create the relative
    default ``runs/publisher-host.json`` in the working tree and depend on the
    real machine identity. Guard behaviour is tested in test_publisher_host.py
    with its own records and identities.
    """

    from services import publisher_host

    record_path = tmp_path_factory.mktemp("publisher-host") / "publisher-host.json"
    monkeypatch.setattr(publisher_host, "_machine_identifier", lambda: TEST_MACHINE_ID)
    monkeypatch.setenv("PUBLISHER_HOST_RECORD_PATH", str(record_path))
    publisher_host.claim(record_path, force=True)
