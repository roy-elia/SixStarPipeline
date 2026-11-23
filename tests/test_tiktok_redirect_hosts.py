"""Which redirect targets the TikTok OAuth flow will accept.

The validator allowed exactly two shapes: a loopback callback, and a
`*.trycloudflare.com` quick tunnel. Neither can serve this integration.

TikTok's Content Posting API requires https and explicitly rejects localhost,
127.0.0.1 and *.local, so the loopback shape is refused at the authorize step
with a `redirect_uri` error. And a Cloudflare *quick* tunnel gets a fresh random
hostname every start, so the registered URL rots the first time the tunnel
restarts - which is exactly how the previously configured one died.

That left no shape that is both accepted and durable. A static HTTPS page the
operator publishes is: it is reachable for the platform's review, it never
changes, and there is no tunnel to keep alive.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from config import Settings


def _settings(redirect: str) -> Settings:
    return Settings(mock_mode=True, tiktok_oauth_redirect_uri=redirect, _env_file=None)


def test_a_published_static_callback_page_is_accepted() -> None:
    redirect = "https://roy-elia.github.io/alcaraz-attack-policies/callback/"
    assert _settings(redirect).tiktok_oauth_redirect_uri == redirect


def test_the_existing_shapes_still_work() -> None:
    """Loopback stays valid for Login Kit flows, which do permit it."""

    for redirect in (
        "http://127.0.0.1:3455/callback/",
        "https://unit-test.trycloudflare.com/callback/",
    ):
        assert _settings(redirect).tiktok_oauth_redirect_uri == redirect


@pytest.mark.parametrize(
    "redirect",
    [
        # Not the operator's own static host.
        "https://attacker.example.com/callback/",
        # Right host, but not a callback endpoint.
        "https://roy-elia.github.io/alcaraz-attack-policies/",
        # Plain http on a public host would expose the code in transit.
        "http://roy-elia.github.io/callback/",
        # A query or fragment can smuggle a second destination past a reader.
        "https://roy-elia.github.io/callback/?next=https://evil.example",
        "https://roy-elia.github.io/callback/#x",
        # Credentials in the URL.
        "https://user:pw@roy-elia.github.io/callback/",
        # Path traversal dressed up as a callback.
        "https://roy-elia.github.io/../callback/",
    ],
)
def test_everything_else_is_still_refused(redirect: str) -> None:
    with pytest.raises(ValidationError):
        _settings(redirect)
