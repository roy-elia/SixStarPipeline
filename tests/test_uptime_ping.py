"""Silence is the alert, so the beat that proves life must be hard to stop."""

from __future__ import annotations

import httpx

from services.uptime_ping import UptimePing


BASE_URL = "https://hc-ping.com/1f3c0a5e-0000-4000-8000-000000000000"


def _recording_client(requests: list[httpx.Request]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text="OK")

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_an_unconfigured_monitor_sends_nothing() -> None:
    """A checkout that never sets the base URL must behave exactly as before."""

    requests: list[httpx.Request] = []
    ping = UptimePing(None, "youtube-to-tiktok", client=_recording_client(requests))

    ping.beat()

    assert requests == []


def test_a_beat_reaches_the_check_for_this_route() -> None:
    """Two agents, two checks: a shared one stays green when one route dies."""

    requests: list[httpx.Request] = []
    ping = UptimePing(BASE_URL, "youtube-to-tiktok", client=_recording_client(requests))

    ping.beat()

    assert [str(request.url) for request in requests] == [
        f"{BASE_URL}/youtube-to-tiktok"
    ]


def test_cycle_start_and_route_failure_have_distinct_monitor_signals() -> None:
    requests: list[httpx.Request] = []
    ping = UptimePing(BASE_URL, "youtube-to-tiktok", client=_recording_client(requests))

    ping.start()
    ping.fail()

    assert [str(request.url) for request in requests] == [
        f"{BASE_URL}/youtube-to-tiktok/start",
        f"{BASE_URL}/youtube-to-tiktok/fail",
    ]


def _refused(url: str, capsys) -> str:
    """Build a ping with a bad URL, beat, and return what the operator was told."""

    requests: list[httpx.Request] = []
    ping = UptimePing(url, "youtube-to-tiktok", client=_recording_client(requests))

    ping.beat()

    captured = capsys.readouterr()
    assert requests == []
    assert "1f3c0a5e" not in captured.err + captured.out
    return captured.err


def test_a_plaintext_monitor_url_is_refused(capsys) -> None:
    """A beat carries a credential in its path; it may not cross the wire in clear."""

    assert "HTTPS" in _refused(BASE_URL.replace("https://", "http://"), capsys)


def test_a_credential_bearing_monitor_url_is_refused(capsys) -> None:
    assert "credentials" in _refused("https://user:pw@hc-ping.com/token", capsys)


def test_a_loopback_monitor_url_is_refused(capsys) -> None:
    """A monitor inside the machine cannot report that the machine stopped."""

    assert "public" in _refused("https://127.0.0.1/token", capsys)


def test_a_local_hostname_monitor_url_is_refused(capsys) -> None:
    assert "public" in _refused("https://localhost/token", capsys)


def _failing_client(error: Exception) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_an_unreachable_monitor_never_stops_a_cycle() -> None:
    """The monitor is the least important thing running; it may not take a cycle."""

    ping = UptimePing(
        BASE_URL,
        "youtube-to-tiktok",
        client=_failing_client(httpx.ConnectError("no route to host")),
    )

    ping.beat()


def test_a_hung_monitor_never_stops_a_cycle() -> None:
    ping = UptimePing(
        BASE_URL,
        "youtube-to-tiktok",
        client=_failing_client(httpx.ReadTimeout("timed out")),
    )

    ping.beat()


def test_a_failed_beat_reports_the_fault_without_the_token(capsys) -> None:
    """The ping URL is a credential; a stack trace or log line must never carry it."""

    ping = UptimePing(
        BASE_URL,
        "youtube-to-tiktok",
        client=_failing_client(httpx.ConnectError("no route to host")),
    )

    ping.beat()

    captured = capsys.readouterr()
    assert "1f3c0a5e" not in captured.err + captured.out
    assert "ConnectError" in captured.err


def _answering_client(status_code: int) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, text="not found")

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_a_refused_beat_is_reported_by_its_status(capsys) -> None:
    """A wrong key or a slug with no check answers 404 and raises nothing.

    Both supervisors spent an evening beating into 400 and then 404 while
    reporting success, which is the exact silence this feature exists to end.
    """

    ping = UptimePing(BASE_URL, "youtube-to-tiktok", client=_answering_client(404))

    ping.beat()

    captured = capsys.readouterr()
    assert "404" in captured.err
    assert "1f3c0a5e" not in captured.err + captured.out


def test_an_accepted_beat_says_nothing(capsys) -> None:
    """A healthy cycle every 15 minutes must not write a line every 15 minutes."""

    ping = UptimePing(BASE_URL, "youtube-to-tiktok", client=_answering_client(200))

    ping.beat()

    assert capsys.readouterr().err == ""
