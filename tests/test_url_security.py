"""SSRF and platform-host boundary tests."""

from __future__ import annotations

import ipaddress

import pytest

import services.url_security as url_security
from services.url_security import validate_public_source_url


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://www.tiktok.com/video/1",
        "https://localhost/video.mp4",
        "https://127.0.0.1/video.mp4",
        "https://169.254.169.254/latest/meta-data",
    ],
)
async def test_rejects_non_public_or_non_https_urls(url: str) -> None:
    with pytest.raises(ValueError):
        await validate_public_source_url(url, resolve_dns=False)


@pytest.mark.asyncio
async def test_rejects_host_outside_platform_allowlist() -> None:
    with pytest.raises(ValueError, match="not trusted"):
        await validate_public_source_url(
            "https://attacker.example/video.mp4",
            resolve_dns=False,
            allowed_host_suffixes=frozenset({"tiktok.com"}),
        )


@pytest.mark.asyncio
async def test_accepts_trusted_subdomain_without_dns_probe() -> None:
    await validate_public_source_url(
        "https://v16.tiktokcdn.com/video.mp4",
        resolve_dns=False,
        allowed_host_suffixes=frozenset({"tiktokcdn.com"}),
    )


@pytest.mark.asyncio
async def test_rejects_dns_resolution_to_private_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        url_security,
        "_resolve_host_addresses",
        lambda _hostname: {ipaddress.ip_address("10.0.0.5")},
    )
    with pytest.raises(ValueError, match="non-public"):
        await validate_public_source_url("https://www.tiktok.com/video/1")

