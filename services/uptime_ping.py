"""Send proof of life outward, so silence is what raises the alarm.

`uptime_heartbeat.py` reports an outage from the first cycle after it ends, and
falls back to the absence of its daily message for a machine that never comes
back. Nobody notices a message that did not arrive. A Mac that rebooted into the
FileVault unlock screen produces exactly that: nothing, indefinitely.

So the beat goes to a third party that is watching for silence.
"""

from __future__ import annotations

import ipaddress
import sys
from urllib.parse import urlparse

import httpx


class UptimePing:
    """Tell an external monitor that this supervisor is still cycling."""

    def __init__(
        self,
        base_url: str | None,
        slug: str,
        *,
        timeout_seconds: float = 10.0,
        client: httpx.Client | None = None,
    ) -> None:
        self._timeout_seconds = timeout_seconds
        self._client = client
        self._url: str | None = None
        if base_url:
            try:
                self._url = _checked_url(base_url, slug)
            except ValueError as exc:
                # A misconfigured monitor disables reporting; it never stops a
                # supervisor from starting. The reason is static text: printing
                # the URL would print the credential.
                print(f"uptime ping disabled: {exc}", file=sys.stderr)

    @staticmethod
    def _report_refusal(response: httpx.Response) -> None:
        """Say when the monitor refused a beat, without saying where it went.

        A wrong ping key answers 400 and a slug with no check behind it answers
        404, and neither raises. Reporting only the status keeps the credential
        out of the log while making a misconfigured monitor impossible to
        mistake for a healthy one.
        """

        if response.is_success:
            return
        print(
            f"uptime ping refused: HTTP {response.status_code}",
            file=sys.stderr,
        )

    def beat(self) -> None:
        """Report one live cycle, whatever the monitor is doing."""

        self._post("")

    def start(self) -> None:
        """Tell the existing monitor that a supervised cycle has started."""

        self._post("/start")

    def fail(self) -> None:
        """Tell the existing monitor that liveness survived but the route failed."""

        self._post("/fail")

    def _post(self, suffix: str) -> None:
        """Send one Healthchecks-compatible signal without exposing its URL."""

        if self._url is None:
            return
        try:
            if self._client is not None:
                self._report_refusal(self._client.post(f"{self._url}{suffix}"))
                return
            with httpx.Client(timeout=self._timeout_seconds) as client:
                self._report_refusal(client.post(f"{self._url}{suffix}"))
        except Exception as exc:  # noqa: BLE001 - a monitor may never stop a cycle
            # The URL is the credential, so only the fault class is reportable.
            print(
                f"uptime ping failed: {exc.__class__.__name__}",
                file=sys.stderr,
            )


def _checked_url(base_url: str, slug: str) -> str:
    """Return the route's ping URL, or refuse a monitor that cannot be trusted.

    The same boundary `services/url_security.py` applies to scraper-supplied
    source URLs, minus the DNS resolution: this URL comes from the operator's
    own `.env`, and a blocking lookup here would sit in supervisor startup.
    """

    parsed = urlparse(base_url)
    if parsed.scheme.lower() != "https":
        raise ValueError("monitor URL must use HTTPS")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("monitor URL must not contain embedded credentials")

    hostname = parsed.hostname
    if not hostname:
        raise ValueError("monitor URL must contain a hostname")
    normalized_host = hostname.rstrip(".").casefold()
    if normalized_host == "localhost" or normalized_host.endswith(
        (".localhost", ".local")
    ):
        raise ValueError("monitor URL hostname is not public")

    try:
        literal_address = ipaddress.ip_address(normalized_host)
    except ValueError:
        literal_address = None
    if literal_address is not None and not literal_address.is_global:
        raise ValueError("monitor URL address is not public")

    return f"{base_url.rstrip('/')}/{slug}"


__all__ = ["UptimePing"]
