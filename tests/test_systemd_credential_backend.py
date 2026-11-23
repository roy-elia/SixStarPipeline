"""SystemdCredentialBackend: the Linux key store. Uses temporary directories only."""

from __future__ import annotations

import json
import os
import stat
import struct
from pathlib import Path

import pytest
from pydantic import SecretStr

import manage_anthropic_key
import scheduler
from services import anthropic_key
from services.anthropic_key import (
    CREDENTIAL_NAME,
    KeyStoreUnavailable,
    SystemdCredentialBackend,
    read_api_key,
)

FAKE_KEY = "sk-ant-api03-" + "Vm8" * 30 + "-TESTONLYAA"
ME = os.getuid()
ANY = 0xFFFFFFFF


def _acl(*entries: tuple[int, int, int]) -> bytes:
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)


# What systemd 255 writes for User=<uid>: owner r, one named user r, mask r.
SYSTEMD_ACL = _acl((0x01, 4, ANY), (0x02, 4, ME), (0x04, 0, ANY), (0x10, 4, ANY), (0x20, 0, ANY))


def _credentials(
    tmp_path: Path, content: bytes | None = FAKE_KEY.encode(), mode: int = 0o400
) -> Path:
    directory = tmp_path / "credentials"
    directory.mkdir()
    if content is not None:
        path = directory / CREDENTIAL_NAME
        path.write_bytes(content)
        path.chmod(mode)
    return directory


def _backend(directory: Path | str | None, **kwargs) -> SystemdCredentialBackend:
    environ = {} if directory is None else {"CREDENTIALS_DIRECTORY": str(directory)}
    return SystemdCredentialBackend(environ, **kwargs)


def test_reads_the_credential_and_strips_one_newline(tmp_path) -> None:
    key = _backend(_credentials(tmp_path, (FAKE_KEY + "\n").encode())).read()
    assert isinstance(key, SecretStr)
    assert key.get_secret_value() == FAKE_KEY
    assert FAKE_KEY not in repr(key)


def test_reads_systemd_ask_password_output_without_newline(tmp_path) -> None:
    assert _backend(_credentials(tmp_path)).read().get_secret_value() == FAKE_KEY


def test_missing_credential_reads_as_absent(tmp_path) -> None:
    backend = _backend(_credentials(tmp_path, content=None))
    assert backend.read() is None
    with pytest.raises(anthropic_key.AnthropicKeyMissing):
        read_api_key(backend)


@pytest.mark.parametrize("directory", [None, ""])
def test_unset_credentials_directory_refuses(directory) -> None:
    with pytest.raises(KeyStoreUnavailable, match="CREDENTIALS_DIRECTORY is not set"):
        _backend(directory).read()


def test_relative_credentials_directory_refuses() -> None:
    with pytest.raises(KeyStoreUnavailable, match="absolute"):
        _backend("run/credentials/x").read()


def test_never_falls_back_to_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    with pytest.raises(KeyStoreUnavailable):
        SystemdCredentialBackend().read()


def test_symlink_refuses(tmp_path) -> None:
    directory = _credentials(tmp_path, content=None)
    target = tmp_path / "elsewhere"
    target.write_text(FAKE_KEY)
    target.chmod(0o400)
    (directory / CREDENTIAL_NAME).symlink_to(target)
    with pytest.raises(KeyStoreUnavailable, match="symlink"):
        _backend(directory).read()


def test_directory_in_place_of_file_refuses(tmp_path) -> None:
    directory = _credentials(tmp_path, content=None)
    (directory / CREDENTIAL_NAME).mkdir()
    with pytest.raises(KeyStoreUnavailable, match="regular file"):
        _backend(directory).read()


@pytest.mark.parametrize("mode", [0o440, 0o404, 0o640, 0o644])
def test_group_or_other_access_refuses(tmp_path, mode) -> None:
    with pytest.raises(KeyStoreUnavailable, match="group or other"):
        _backend(_credentials(tmp_path, mode=mode)).read()


def _fake_owner(monkeypatch, uid: int, mode: int) -> None:
    real_fstat = os.fstat

    def fstat(fd):
        values = list(real_fstat(fd))
        values[stat.ST_UID] = uid
        values[stat.ST_MODE] = stat.S_IFREG | mode
        return os.stat_result(values)

    monkeypatch.setattr(anthropic_key.os, "fstat", fstat)


def test_owned_by_another_user_refuses(tmp_path, monkeypatch) -> None:
    directory = _credentials(tmp_path)
    _fake_owner(monkeypatch, ME + 1, 0o400)
    with pytest.raises(KeyStoreUnavailable, match="owned by this user"):
        _backend(directory).read()


def test_root_owned_with_systemd_acl_for_this_user_is_accepted(tmp_path, monkeypatch) -> None:
    directory = _credentials(tmp_path)
    _fake_owner(monkeypatch, 0, 0o440)
    backend = _backend(directory, acl_reader=lambda _fd: SYSTEMD_ACL)
    assert backend.read().get_secret_value() == FAKE_KEY


@pytest.mark.parametrize(
    "acl",
    [
        None,
        _acl((0x01, 4, ANY), (0x02, 4, ME + 1), (0x10, 4, ANY), (0x20, 0, ANY)),
        _acl((0x01, 4, ANY), (0x02, 4, ME), (0x08, 4, 1000), (0x10, 4, ANY), (0x20, 0, ANY)),
        _acl((0x01, 4, ANY), (0x02, 6, ME), (0x10, 6, ANY), (0x20, 0, ANY)),
        _acl((0x01, 4, ANY), (0x02, 4, ME), (0x10, 4, ANY), (0x20, 4, ANY)),
        b"\x02\x00\x00\x00\x01",
    ],
    ids=["no-acl", "other-user", "named-group", "user-write", "other-read", "malformed"],
)
def test_root_owned_without_an_acl_limited_to_this_user_refuses(
    tmp_path, monkeypatch, acl
) -> None:
    directory = _credentials(tmp_path)
    _fake_owner(monkeypatch, 0, 0o440)
    with pytest.raises(KeyStoreUnavailable, match="root-owned"):
        _backend(directory, acl_reader=lambda _fd: acl).read()


def test_root_owned_with_other_bits_refuses_even_with_a_good_acl(tmp_path, monkeypatch) -> None:
    directory = _credentials(tmp_path)
    _fake_owner(monkeypatch, 0, 0o444)
    with pytest.raises(KeyStoreUnavailable):
        _backend(directory, acl_reader=lambda _fd: SYSTEMD_ACL).read()


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (b"", "empty"),
        (b"\n", "empty"),
        ((FAKE_KEY + "\n\n").encode(), "whitespace"),
        (("  " + FAKE_KEY).encode(), "whitespace"),
        ((FAKE_KEY[:20] + " " + FAKE_KEY[20:]).encode(), "whitespace"),
        ((FAKE_KEY + "\r").encode(), "whitespace"),
        (b"not-an-anthropic-key-at-all-1234567890", "shaped like"),
        (("sk-ant-" + "é" * 10).encode(), "ASCII"),
        (b"sk-ant-" + b"A" * 5000, "too large"),
    ],
)
def test_malformed_contents_refuse_without_echoing_them(tmp_path, content, message) -> None:
    with pytest.raises(KeyStoreUnavailable, match=message) as failure:
        _backend(_credentials(tmp_path, content)).read()
    text = str(failure.value)
    assert FAKE_KEY not in text and FAKE_KEY[:20] not in text and "sk-ant-" not in text


def test_redactor_strips_a_key_quoted_in_an_error() -> None:
    message = f"provider rejected {FAKE_KEY} with 401"
    assert FAKE_KEY not in anthropic_key.redact_anthropic_keys(message)


def test_delete_refuses_and_names_the_root_command() -> None:
    with pytest.raises(KeyStoreUnavailable) as failure:
        _backend("/run/credentials/x").delete()
    assert "sudo rm /etc/credstore.encrypted/anthropic_api_key" in str(failure.value)


def test_credentials_directory_reaches_children_but_anthropic_values_do_not() -> None:
    source = {
        "PATH": "/usr/bin",
        "CREDENTIALS_DIRECTORY": "/run/credentials/alcaraz-attack-pipeline.service",
        "ANTHROPIC_API_KEY": FAKE_KEY,
        "ANTHROPIC_AUTH_TOKEN": "token",
        "ANTHROPIC_BASE_URL": "https://example.invalid",
    }
    environment = scheduler.sanitized_environment(source)
    assert environment["CREDENTIALS_DIRECTORY"] == source["CREDENTIALS_DIRECTORY"]
    assert not {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"} & set(
        environment
    )
    assert all(FAKE_KEY not in value for value in environment.values())


def test_set_command_keeps_the_key_off_argv_and_out_of_the_shell() -> None:
    command = anthropic_key.SYSTEMD_SET_COMMAND
    assert command.startswith('systemd-ask-password -n "Anthropic API key:" | ')
    assert (
        "sudo systemd-creds encrypt --name=anthropic_api_key - "
        "/etc/credstore.encrypted/anthropic_api_key" in command
    )
    assert command.endswith("sudo chmod 0600 /etc/credstore.encrypted/anthropic_api_key")
    assert "$" not in command and "echo" not in command



def test_linux_set_and_delete_print_root_commands_without_taking_a_key() -> None:
    code, payload = manage_anthropic_key.run("set", system="Linux")
    assert code == 0
    assert payload["run_this_yourself_over_ssh"] == anthropic_key.SYSTEMD_SET_COMMAND
    code, payload = manage_anthropic_key.run("delete", system="Linux")
    assert payload == {
        "run_this_yourself_over_ssh": "sudo rm /etc/credstore.encrypted/anthropic_api_key"
    }


def test_linux_status_inside_the_unit_reports_last_four_only(tmp_path) -> None:
    directory = _credentials(tmp_path)
    blob = tmp_path / "blob"
    blob.write_bytes(b"ciphertext")
    unit_text = "[Service]\n" + manage_anthropic_key.CREDENTIAL_DIRECTIVE + "\n"
    payload = manage_anthropic_key.linux_status(
        _backend(directory),
        credstore=blob,
        unit_reader=lambda _unit: unit_text,
        active_reader=lambda _unit: "active",
        running_reader=lambda _unit: True,
        environ={"CREDENTIALS_DIRECTORY": str(directory)},
    )
    assert payload["blob"]["exists"] is True
    # A temporary file is not root-owned, so the blob check reports it.
    assert payload["blob"]["root_owned_0600"] is False
    assert payload["service"] == {
        "unit": "alcaraz-attack-pipeline.service",
        "active": "active",
        "loads_credential": True,
        "credential_present_in_running_unit": True,
    }
    assert payload["readable_here"] is True
    assert payload["last4"] == FAKE_KEY[-4:]
    assert FAKE_KEY[:-4] not in json.dumps(payload)


def test_linux_status_outside_the_unit_never_reads_the_key(tmp_path) -> None:
    class Forbidden:
        def read(self):
            raise AssertionError("status outside the unit must not try to read the key")

        def delete(self):
            return False

    payload = manage_anthropic_key.linux_status(
        Forbidden(),
        credstore=tmp_path / "missing",
        unit_reader=lambda _unit: "[Service]\n",
        active_reader=lambda _unit: "active",
        running_reader=lambda _unit: False,
        environ={},
    )
    assert payload["blob"] == {"exists": False}
    assert payload["service"]["loads_credential"] is False
    assert "run-with-anthropic-key.sh" in payload["readable_here"]
