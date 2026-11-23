"""Read the Anthropic API key from the operating system's secret store.

The key is never read from ``.env`` or the environment, never placed on an
argv, and never written anywhere. It is read at call time and held in a
``SecretStr`` that is passed straight to the SDK client.

macOS reads the login Keychain. Linux reads a systemd credential that the
service manager decrypts from /etc/credstore.encrypted/ into the unit's
$CREDENTIALS_DIRECTORY. Neither is proof against a process running as the same
user; see docs/FIELD_NOTES.md for the real backstops (a dedicated key, a
Console spend limit, rotation).
"""

from __future__ import annotations

import errno
import os
import platform
import re
import stat
import struct
import subprocess
from pathlib import Path
from typing import Callable, Mapping, Protocol

from pydantic import SecretStr

KEYCHAIN_SERVICE = "com.alcarazattack.anthropic-api-key"
KEYCHAIN_ACCOUNT = "pipeline"
SECURITY_BINARY = "/usr/bin/security"
# `security` exits 44 when the item does not exist.
_ITEM_NOT_FOUND = 44
_TIMEOUT_SECONDS = 15

# Credential variables the SDK would read on its own. ANTHROPIC_BASE_URL is
# not refused: the adapter pins the API host explicitly, so it has no effect.
FORBIDDEN_ENVIRONMENT_NAMES = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")

# Anthropic keys: "sk-ant-" then the key type and body. No leading word
# boundary, so a key glued to other text is still caught.
ANTHROPIC_KEY_PATTERN = re.compile(r"sk-ant-[A-Za-z0-9_-]{8,}")

SET_COMMAND = (
    f"{SECURITY_BINARY} add-generic-password -U -s {KEYCHAIN_SERVICE} "
    f"-a {KEYCHAIN_ACCOUNT} -w"
)


# systemd credential on Linux. The blob is encrypted with the host key by
# `systemd-creds encrypt`; only root can decrypt it, and the service manager
# hands the plaintext to the unit through $CREDENTIALS_DIRECTORY.
CREDENTIAL_NAME = "anthropic_api_key"
CREDSTORE_PATH = f"/etc/credstore.encrypted/{CREDENTIAL_NAME}"
SYSTEMD_SET_COMMAND = (
    f'systemd-ask-password -n "Anthropic API key:" | sudo systemd-creds encrypt '
    f"--name={CREDENTIAL_NAME} - {CREDSTORE_PATH} && sudo chmod 0600 {CREDSTORE_PATH}"
)
SYSTEMD_DELETE_COMMAND = f"sudo rm {CREDSTORE_PATH}"
_MAX_CREDENTIAL_BYTES = 4096
# POSIX ACL xattr layout (linux/posix_acl_xattr.h): a 4-byte version header,
# then 8-byte entries of (tag u16, perm u16, id u32), little-endian.
_ACL_XATTR = "system.posix_acl_access"
_ACL_USER_OBJ, _ACL_USER, _ACL_GROUP_OBJ = 0x01, 0x02, 0x04
_ACL_GROUP, _ACL_MASK, _ACL_OTHER = 0x08, 0x10, 0x20
_ACL_READ, _ACL_WRITE, _ACL_EXECUTE = 0x4, 0x2, 0x1


class KeyStoreUnavailable(RuntimeError):
    """The secret store cannot be used on this host."""


class AnthropicKeyMissing(RuntimeError):
    """No Anthropic API key is stored."""


class KeyBackend(Protocol):
    def read(self) -> SecretStr | None: ...

    def delete(self) -> bool: ...


class MacKeychainBackend:
    """Generic-password item in the login Keychain."""

    def __init__(self, security_binary: str = SECURITY_BINARY) -> None:
        self.security_binary = security_binary

    def read(self) -> SecretStr | None:
        result = self._run("find-generic-password", "-w")
        if result.returncode == _ITEM_NOT_FOUND:
            return None
        if result.returncode != 0:
            raise KeyStoreUnavailable(
                f"Keychain read failed with exit status {result.returncode}"
            )
        value = result.stdout.rstrip("\r\n")
        return SecretStr(value) if value else None

    def delete(self) -> bool:
        result = self._run("delete-generic-password")
        if result.returncode == _ITEM_NOT_FOUND:
            return False
        if result.returncode != 0:
            raise KeyStoreUnavailable(
                f"Keychain delete failed with exit status {result.returncode}"
            )
        return True

    def _run(self, command: str, *extra: str) -> subprocess.CompletedProcess[str]:
        if not Path(self.security_binary).is_file():
            raise KeyStoreUnavailable(f"{self.security_binary} is not available")
        # Shell-free, with a minimal environment. The key only ever arrives on
        # the captured stdout; stderr is discarded so no diagnostic can echo it.
        return subprocess.run(
            [
                self.security_binary,
                command,
                "-s",
                KEYCHAIN_SERVICE,
                "-a",
                KEYCHAIN_ACCOUNT,
                *extra,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            check=False,
            shell=False,
            timeout=_TIMEOUT_SECONDS,
            env={"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "")},
        )


class UnsupportedKeyBackend:
    """Placeholder for hosts without a designed secret store."""

    def __init__(self, system: str) -> None:
        self.system = system

    def read(self) -> SecretStr | None:
        raise KeyStoreUnavailable(
            f"no Anthropic key store is designed for {self.system}; "
            "only macOS and Linux (systemd credentials) are supported"
        )

    def delete(self) -> bool:
        return bool(self.read())


AclReader = Callable[[int], bytes | None]


def _read_posix_acl(fd: int) -> bytes | None:
    getxattr = getattr(os, "getxattr", None)
    if getxattr is None:
        return None
    try:
        return getxattr(fd, _ACL_XATTR)
    except OSError as exc:
        if exc.errno in (errno.ENODATA, errno.ENOTSUP, getattr(errno, "ENOATTR", -1)):
            return None
        raise


def _acl_grants_only(acl: bytes, uid: int) -> bool:
    """True when the ACL lets this uid read and gives nobody else anything.

    systemd 255 hands a credential to a non-root ``User=`` this way: the file
    stays root-owned with mode 0400 and gains one named-user entry. The group
    bits that ``stat`` reports are then the ACL mask, not a group grant.
    """

    if len(acl) < 4 or (len(acl) - 4) % 8:
        return False
    named_user_readable = False
    for offset in range(4, len(acl), 8):
        tag, perm, entry_id = struct.unpack_from("<HHI", acl, offset)
        if tag == _ACL_USER:
            if entry_id != uid or perm & (_ACL_WRITE | _ACL_EXECUTE):
                return False
            named_user_readable = bool(perm & _ACL_READ)
        elif tag in (_ACL_GROUP_OBJ, _ACL_OTHER, _ACL_GROUP):
            if perm:
                return False
        elif tag == _ACL_USER_OBJ:
            if perm & (_ACL_WRITE | _ACL_EXECUTE):
                return False
        elif tag != _ACL_MASK:
            return False
    return named_user_readable


class SystemdCredentialBackend:
    """$CREDENTIALS_DIRECTORY/anthropic_api_key, as systemd provides it.

    Never falls back to .env or the environment: outside the unit (or the
    run-with-anthropic-key.sh wrapper) the key is simply unavailable.
    """

    def __init__(
        self,
        environ: Mapping[str, str] | None = None,
        *,
        acl_reader: AclReader = _read_posix_acl,
    ) -> None:
        self._environ = environ
        self._acl_reader = acl_reader

    def read(self) -> SecretStr | None:
        environ = os.environ if self._environ is None else self._environ
        directory = environ.get("CREDENTIALS_DIRECTORY", "")
        if not directory:
            raise KeyStoreUnavailable(
                "CREDENTIALS_DIRECTORY is not set: the key is only available inside "
                "alcaraz-attack-pipeline.service or "
                "deploy/oracle-free/run-with-anthropic-key.sh"
            )
        if not os.path.isabs(directory):
            raise KeyStoreUnavailable("CREDENTIALS_DIRECTORY must be an absolute path")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        path = os.path.join(directory, CREDENTIAL_NAME)
        try:
            fd = os.open(path, flags)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise KeyStoreUnavailable("the credential must not be a symlink") from None
            raise KeyStoreUnavailable(
                f"the credential could not be opened ({errno.errorcode.get(exc.errno, exc.errno)})"
            ) from None
        try:
            self._check_access(fd)
            data = os.read(fd, _MAX_CREDENTIAL_BYTES + 1)
        finally:
            os.close(fd)
        return SecretStr(_parse_key(data))

    def delete(self) -> bool:
        raise KeyStoreUnavailable(
            "the encrypted credential belongs to root; remove it with: "
            + SYSTEMD_DELETE_COMMAND
        )

    def _check_access(self, fd: int) -> None:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode):
            raise KeyStoreUnavailable("the credential must be a regular file")
        mode = stat.S_IMODE(metadata.st_mode)
        uid = os.getuid()
        if metadata.st_uid == uid:
            if mode & 0o077:
                raise KeyStoreUnavailable(
                    "the credential must not be readable by group or other"
                )
            return
        if metadata.st_uid != 0:
            raise KeyStoreUnavailable("the credential must be owned by this user")
        # Root-owned: acceptable only as systemd's ACL grant to this user alone.
        acl = self._acl_reader(fd)
        if mode & 0o007 or mode & 0o033 or acl is None or not _acl_grants_only(acl, uid):
            raise KeyStoreUnavailable(
                "the credential is root-owned without an ACL limited to this user"
            )


def _parse_key(data: bytes) -> str:
    """Validate the credential without ever echoing it in an error."""

    if len(data) > _MAX_CREDENTIAL_BYTES:
        raise KeyStoreUnavailable("the credential is too large to be an API key")
    if data.endswith(b"\n"):
        data = data[:-1]
    if not data:
        raise KeyStoreUnavailable("the credential is empty")
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        raise KeyStoreUnavailable("the credential is not ASCII text") from None
    if any(character.isspace() for character in text):
        raise KeyStoreUnavailable("the credential contains whitespace")
    if not ANTHROPIC_KEY_PATTERN.fullmatch(text):
        raise KeyStoreUnavailable("the credential is not shaped like an Anthropic key")
    return text


def redact_anthropic_keys(text: str) -> str:
    return ANTHROPIC_KEY_PATTERN.sub("[redacted-anthropic-key]", text)


def default_backend() -> KeyBackend:
    system = platform.system()
    if system == "Darwin":
        return MacKeychainBackend()
    if system == "Linux":
        return SystemdCredentialBackend()
    return UnsupportedKeyBackend(system)


def read_api_key(backend: KeyBackend | None = None) -> SecretStr:
    """Return the stored key or raise; never consults the environment."""

    key = (backend or default_backend()).read()
    if key is None:
        raise AnthropicKeyMissing(
            "no Anthropic API key is stored; run manage_anthropic_key.py set"
        )
    return key


def key_suffix(key: SecretStr) -> str:
    value = key.get_secret_value()
    return value[-4:] if len(value) >= 8 else "????"


def forbidden_environment_names(environ: dict[str, str] | None = None) -> list[str]:
    """Names of credential variables present in the process environment."""

    source = os.environ if environ is None else environ
    return [name for name in FORBIDDEN_ENVIRONMENT_NAMES if name in source]


def env_file_names_forbidden_keys(env_file: Path) -> list[str]:
    """Names of credential variables assigned in an env file.

    Only variable names are inspected; values are never kept or returned.
    """

    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    found: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].lstrip()
        name = stripped.split("=", 1)[0].strip() if "=" in stripped else ""
        if name in FORBIDDEN_ENVIRONMENT_NAMES and name not in found:
            found.append(name)
    return found
