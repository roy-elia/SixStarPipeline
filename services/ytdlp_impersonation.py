"""Opt-in browser impersonation for yt-dlp TikTok requests.

Datacenter IPs are fingerprinted harder than a home connection, so a cloud host
may need yt-dlp's ``--impersonate`` to reach TikTok at all. yt-dlp only honours
that flag when the optional ``curl_cffi`` package is importable; without it the
request either errors or goes out with the default fingerprint. Neither is
acceptable once impersonation is configured, so a missing dependency raises.
"""

from __future__ import annotations

import importlib.util
from urllib.parse import urlparse

from config import Settings


IMPERSONATION_TARGET = "chrome"
_TIKTOK_HOSTS = frozenset({"tiktok.com"})


class YtDlpImpersonationUnavailableError(RuntimeError):
    """Impersonation is configured but yt-dlp cannot perform it on this host."""


def is_tiktok_url(url: str) -> bool:
    """Return whether ``url`` points at TikTok or one of its subdomains."""

    try:
        host = (urlparse(url).hostname or "").casefold().rstrip(".")
    except ValueError:
        return False
    return any(host == base or host.endswith(f".{base}") for base in _TIKTOK_HOSTS)


def require_impersonation_support() -> None:
    """Raise unless yt-dlp's impersonation backend is importable here."""

    if importlib.util.find_spec("curl_cffi") is None:
        raise YtDlpImpersonationUnavailableError(
            "TIKTOK_DOWNLOAD_IMPERSONATION_ENABLED requires the curl_cffi package "
            "(pip install -r requirements-impersonation.txt)"
        )


def tiktok_impersonation_args(settings: Settings, url: str) -> list[str]:
    """Return the yt-dlp arguments that impersonate Chrome for a TikTok URL."""

    if not settings.tiktok_download_impersonation_enabled or not is_tiktok_url(url):
        return []
    require_impersonation_support()
    return ["--impersonate", IMPERSONATION_TARGET]
