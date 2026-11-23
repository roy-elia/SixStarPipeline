"""A failed publish must record why, not just which exception class fired."""

from __future__ import annotations

import httpx

from graph import _describe_publish_failure


def _http_error(status: int, body: object, reason: str = "") -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://open.tiktokapis.com/v2/post/publish/video/init/")
    response = httpx.Response(
        status,
        json=body,
        request=request,
        extensions={"reason_phrase": reason.encode()} if reason else None,
    )
    return httpx.HTTPStatusError("boom", request=request, response=response)


def test_a_provider_rejection_records_its_status_and_error_code() -> None:
    detail = _describe_publish_failure(
        _http_error(401, {"error": {"code": "access_token_invalid"}})
    )

    assert "HTTP 401" in detail
    assert "access_token_invalid" in detail


def test_a_youtube_style_error_status_is_kept() -> None:
    detail = _describe_publish_failure(
        _http_error(403, {"error": {"status": "PERMISSION_DENIED", "code": 403}})
    )

    assert "HTTP 403" in detail
    assert "PERMISSION_DENIED" in detail


def test_a_non_json_body_still_yields_the_status() -> None:
    request = httpx.Request("POST", "https://open.tiktokapis.com/v2/post/publish/video/init/")
    response = httpx.Response(502, text="<html>bad gateway</html>", request=request)
    error = httpx.HTTPStatusError("boom", request=request, response=response)

    assert _describe_publish_failure(error) == "HTTPStatusError HTTP 502 Bad Gateway"


def test_an_error_without_a_response_falls_back_to_its_class_name() -> None:
    assert _describe_publish_failure(TimeoutError("slow")) == "TimeoutError"


def test_the_detail_never_carries_request_material() -> None:
    """The URL and body can hold tokens, so neither may reach the ledger."""

    detail = _describe_publish_failure(
        _http_error(400, {"error": {"code": "spam_risk_too_many_posts"}})
    )

    assert "open.tiktokapis.com" not in detail
    assert "https://" not in detail
    assert detail == "HTTPStatusError HTTP 400 Bad Request (spam_risk_too_many_posts)"
