"""Asynchronous publishing wrappers for YouTube Shorts and TikTok.

Both publishers upload a locally rendered MP4 produced by the self-hosted
Remotion renderer. There is no CDN: the file is validated for containment
within the configured render output directory, then streamed to the platform.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Callable
from uuid import uuid4

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from config import Settings, get_settings, secret_value
from models import (
    OptimizedMetadata,
    Platform,
    PublicationResult,
    PublicationState,
    RenderedAsset,
    TikTokCreatorOptions,
    TikTokPostConsent,
    TikTokPrivacyLevel,
    YouTubeChannelIdentity,
    YouTubePostDisclosure,
    YouTubePlaylist,
)
from services.media_integrity import require_matching_sha256
from services.oauth_tokens import AccessTokenSource, build_access_token_source
from services.url_security import validate_public_source_url
from services.youtube_playlists import playlist_ids_for


RETRYABLE_HTTP_STATUS_CODES = {408, 409, 425, 429, 500, 502, 503, 504}
TIKTOK_CAPTION_LIMIT = 2200
TIKTOK_MAX_SINGLE_CHUNK_BYTES = 64 * 1024 * 1024

YOUTUBE_SAFE_PRIVACY_STATUSES = frozenset({"private", "unlisted"})
YOUTUBE_MAX_STALLED_CHUNK_ATTEMPTS = 3
YOUTUBE_PROCESSING_POLL_CEILING_SECONDS = 30.0
YOUTUBE_API_HOST = "www.googleapis.com"
YOUTUBE_UPLOAD_HOST_SUFFIXES = frozenset({"googleapis.com"})
TIKTOK_API_HOST = "open.tiktokapis.com"
TIKTOK_UPLOAD_HOST_SUFFIXES = frozenset({"tiktokapis.com"})


def is_safe_visibility(settings: Settings, platform: Platform) -> bool:
    """Return whether the configured visibility is a non-public, first-post-safe audience."""

    if platform == Platform.YOUTUBE_SHORTS:
        return settings.youtube_privacy_status in YOUTUBE_SAFE_PRIVACY_STATUSES
    if platform == Platform.TIKTOK:
        return settings.tiktok_privacy_level == TikTokPrivacyLevel.SELF_ONLY
    return False


def enforce_visibility_policy(
    settings: Settings,
    platform: Platform,
    *,
    is_first_post: bool,
    tiktok_privacy_level: TikTokPrivacyLevel | None = None,
) -> None:
    """Fail closed unless the requested visibility is allowed for this post.

    A safe audience (YouTube private/unlisted, TikTok SELF_ONLY) is always allowed.
    A public/non-private audience additionally requires the operator opt-in
    (ALLOW_PUBLIC_POSTS=true). New deployments retain a private-first gate unless
    an established destination has been verified and the separate override disabled.
    """

    safe_visibility = is_safe_visibility(settings, platform)
    if platform == Platform.TIKTOK and tiktok_privacy_level is not None:
        safe_visibility = tiktok_privacy_level == TikTokPrivacyLevel.SELF_ONLY
    if safe_visibility:
        return
    if not settings.allow_public_posts:
        raise ValueError(
            "public/non-private visibility requires ALLOW_PUBLIC_POSTS=true"
        )
    if is_first_post and settings.publisher_require_private_first_post:
        raise ValueError(
            "the first authorized post to a platform must use a private/unlisted "
            "(YouTube) or SELF_ONLY (TikTok) audience; enable public visibility only "
            "after the first canary post is verified"
        )


def _is_retryable_exception(exc: BaseException) -> bool:
    """Return True when an outbound request should be retried."""

    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_HTTP_STATUS_CODES
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


def _raise_for_retryable_status(response: httpx.Response) -> None:
    """Raise only for status codes that tenacity should retry."""

    if response.status_code in RETRYABLE_HTTP_STATUS_CODES:
        raise httpx.HTTPStatusError(
            f"retryable HTTP status {response.status_code}",
            request=response.request,
            response=response,
        )


def _utf16_code_unit_length(value: str) -> int:
    """Count UTF-16 code units as required by TikTok's caption boundary."""

    return len(value.encode("utf-16-le")) // 2


def _credential_api_url(
    base_url: object,
    path: str,
    *,
    official_host: str,
    settings: Settings,
) -> str:
    """Build a bearer-bearing URL and pin it to the official API origin in live mode."""

    url = httpx.URL(f"{str(base_url).rstrip('/')}/{path.lstrip('/')}")
    if not settings.publisher_allow_test_endpoints and (
        url.scheme != "https" or url.host != official_host
    ):
        raise ValueError("publisher credential request must use the official HTTPS API host")
    if url.username or url.password:
        raise ValueError("publisher API URL must not contain embedded credentials")
    return str(url)


class YouTubeShortsPublisher:
    """Publish approved assets to YouTube Shorts via Data API v3."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: httpx.AsyncClient | None = None,
        token_source: AccessTokenSource | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._client = client or httpx.AsyncClient(timeout=self.settings.request_timeout_seconds)
        self._owns_client = client is None
        self._token_source = token_source
        if self._token_source is None and not self.settings.use_mock_publisher:
            self._token_source = build_access_token_source(
                "youtube", self.settings, client=self._client
            )

    async def __aenter__(self) -> "YouTubeShortsPublisher":
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the owned HTTP client and any owned token source."""

        if self._token_source is not None:
            await self._token_source.aclose()
        if self._owns_client:
            await self._client.aclose()

    async def publish_short(
        self,
        video_path: str,
        metadata: OptimizedMetadata,
        *,
        approved_channel_identity: YouTubeChannelIdentity | None = None,
        post_disclosure: YouTubePostDisclosure | None = None,
        is_first_post: bool = True,
        revalidate_rights: Callable[[], None] | None = None,
        claim_publication: Callable[[], None] | None = None,
    ) -> PublicationResult:
        """Publish a locally rendered video as a YouTube Short."""

        if metadata.platform != Platform.YOUTUBE_SHORTS:
            raise ValueError("YouTubeShortsPublisher requires youtube_shorts metadata")
        if post_disclosure is None:
            # Compatibility for direct service callers that predate the graph's
            # digest-bound decision. The graph always supplies the per-run
            # value; standalone callers receive the explicit operator default.
            post_disclosure = YouTubePostDisclosure(
                contains_synthetic_media=self.settings.youtube_contains_synthetic_media,
                reason="Standalone publisher used the configured disclosure default.",
            )

        title, description = self._ensure_shorts_marker(metadata)
        if self.settings.use_mock_publisher:
            if claim_publication is not None:
                claim_publication()
            await asyncio.sleep(1)
            video_id = f"mock-{uuid4().hex[:12]}"
            return PublicationResult(
                platform=Platform.YOUTUBE_SHORTS,
                visibility=self.settings.youtube_privacy_status,
                publication_id=video_id,
                post_id=video_id,
                share_url=f"https://youtube.com/shorts/{video_id}",
                playlist=metadata.playlist,
            )

        enforce_visibility_policy(
            self.settings,
            Platform.YOUTUBE_SHORTS,
            is_first_post=is_first_post,
        )
        source_path = validate_local_video_source(video_path, self.settings)
        if revalidate_rights is not None:
            revalidate_rights()
        if approved_channel_identity is None:
            raise ValueError("live YouTube publishing requires an approved channel identity")
        latest_channel_identity = await self.fetch_channel_identity()
        self.validate_expected_channel_identity(latest_channel_identity)
        if latest_channel_identity != approved_channel_identity:
            raise ValueError(
                "YouTube channel identity changed after approval; review is required again"
            )
        if claim_publication is not None:
            claim_publication()
        upload_url = await self._create_resumable_upload_session(
            title=title,
            description=description,
            metadata=metadata,
            total_size=source_path.stat().st_size,
            post_disclosure=post_disclosure,
        )
        await validate_public_source_url(
            upload_url,
            resolve_dns=self.settings.provider_upload_dns_validation_enabled,
            allowed_host_suffixes=(
                self.settings.youtube_upload_host_suffixes
                if self.settings.publisher_allow_test_endpoints
                else YOUTUBE_UPLOAD_HOST_SUFFIXES
            ),
        )
        video_id = await self._upload_video_chunks(
            source_path=source_path,
            upload_url=upload_url,
        )
        await self._wait_for_youtube_processing(video_id)
        playlist, playlist_error = await self._file_in_playlist(video_id, metadata)
        return PublicationResult(
            platform=Platform.YOUTUBE_SHORTS,
            visibility=self.settings.youtube_privacy_status,
            publication_id=video_id,
            post_id=video_id,
            share_url=f"https://youtube.com/shorts/{video_id}",
            playlist=playlist,
            playlist_error=playlist_error,
        )

    async def _file_into_playlists(self, video_id: str, title: str) -> None:
        """Add the published Short to the standing playlists its title earns.

        Best-effort by construction. The upload is the product and the video is
        already live by the time this runs; a filing failure must never turn a
        live post into a failed run, because the publish ledger would then hold
        the source as unusable forever.

        The granted token carries `youtube.upload`, which does not permit
        `playlistItems.insert`, so every call here answers 403 until the
        operator re-authorizes with the wider `youtube` scope. That is the
        expected dormant state, not an error worth failing on.
        """

        playlist_ids = playlist_ids_for(title, settings=self.settings)
        if not playlist_ids or self.settings.use_mock_publisher:
            return
        try:
            token = await self._access_token()
        except Exception:  # noqa: BLE001 - filing never fails a live post
            return
        for playlist_id in playlist_ids:
            try:
                await self._client.post(
                    self._youtube_api_url("/playlistItems"),
                    params={"part": "snippet"},
                    headers={"Authorization": f"Bearer {token}"},
                    json={
                        "snippet": {
                            "playlistId": playlist_id,
                            "resourceId": {
                                "kind": "youtube#video",
                                "videoId": video_id,
                            },
                        }
                    },
                )
            except Exception:  # noqa: BLE001 - see the docstring
                continue

    async def fetch_channel_identity(self) -> YouTubeChannelIdentity:
        """Query the authenticated destination channel for approval and revalidation."""

        if self.settings.use_mock_publisher:
            return YouTubeChannelIdentity(
                channel_id="mock-youtube-channel",
                channel_title="Mock YouTube Channel",
                custom_url="@mock",
            )
        token = await self._access_token()
        response = await self._client.get(
            self._youtube_api_url("/channels"),
            params={"part": "id,snippet", "mine": "true"},
            headers={"Authorization": f"Bearer {token}"},
        )
        _raise_for_retryable_status(response)
        response.raise_for_status()
        payload = response.json()
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            raise ValueError("YouTube channel query did not return exactly one channel")
        item = items[0]
        snippet = item.get("snippet")
        if not isinstance(snippet, dict):
            raise ValueError("YouTube channel query did not return channel details")
        identity = YouTubeChannelIdentity(
            channel_id=item.get("id"),
            channel_title=snippet.get("title"),
            custom_url=snippet.get("customUrl"),
        )
        self.validate_expected_channel_identity(identity)
        return identity

    def validate_expected_channel_identity(
        self,
        identity: YouTubeChannelIdentity,
    ) -> None:
        """Fail closed unless OAuth resolves to the configured destination channel."""

        if self.settings.use_mock_publisher:
            return
        expected_channel_id = self.settings.youtube_expected_channel_id
        if not expected_channel_id:
            raise ValueError(
                "live YouTube publishing requires YOUTUBE_EXPECTED_CHANNEL_ID"
            )
        if identity.channel_id != expected_channel_id:
            raise ValueError(
                "authenticated YouTube channel does not match "
                "YOUTUBE_EXPECTED_CHANNEL_ID"
            )

    def _playlist_id_for(self, playlist: YouTubePlaylist) -> str | None:
        """Resolve the configured playlist ID, or None when it was never set."""

        configured = {
            YouTubePlaylist.NEXT_GEN: self.settings.youtube_playlist_id_next_gen,
            YouTubePlaylist.GOAT_MOMENTS: (
                self.settings.youtube_playlist_id_goat_moments
            ),
        }
        return configured.get(playlist)

    async def _file_in_playlist(
        self,
        video_id: str,
        metadata: OptimizedMetadata,
    ) -> tuple[YouTubePlaylist | None, str | None]:
        """Add the uploaded video to its playlist, reporting instead of raising.

        The upload has already succeeded and the publish has already been claimed
        in the ledger by the time this runs. Raising here would abandon a video
        that is live on the channel and leave the ledger disagreeing with what
        YouTube actually holds, so every failure is returned as text for the
        caller to log. It is reported, never swallowed: an unfiled video is not
        reported as filed.
        """

        playlist = metadata.playlist
        if playlist is None:
            return None, None
        if not self.settings.youtube_playlist_filing_enabled:
            return None, "playlist filing is disabled by least-privilege policy"
        playlist_id = self._playlist_id_for(playlist)
        if not playlist_id:
            return None, f"no playlist ID configured for {playlist.value}"

        try:
            token = await self._access_token()
            response = await self._client.post(
                self._youtube_api_url("/playlistItems"),
                params={"part": "snippet"},
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "snippet": {
                        "playlistId": playlist_id,
                        "resourceId": {
                            "kind": "youtube#video",
                            "videoId": video_id,
                        },
                    }
                },
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            # 403 here almost always means the token predates the playlist scope.
            return None, (
                f"playlist filing rejected with HTTP {exc.response.status_code}; "
                "re-run authorize_youtube.py if the token predates the optional "
                "youtube.force-ssl scope"
            )
        except Exception as exc:  # noqa: BLE001 - see docstring
            return None, f"playlist filing failed: {type(exc).__name__}"
        return playlist, None

    def _ensure_shorts_marker(self, metadata: OptimizedMetadata) -> tuple[str, str]:
        """Render the title and the description block, and guarantee the marker.

        The description has a fixed shape: the caption's own lines, a blank line,
        then one line carrying every hashtag, then the credit lines. The blank
        line is what separates the hook from the tag block when YouTube renders
        it; joining every part with a single newline runs the hook straight into
        the tags and buries it.

        The description is uncapped here, so any grant-required attribution can
        simply be carried as its own line.
        """

        title = metadata.title
        caption = "\n".join(
            line.strip() for line in metadata.caption.splitlines() if line.strip()
        )
        hashtag_line = " ".join(dict.fromkeys(metadata.hashtags))

        credit_lines = []
        source_credit = (metadata.source_credit or "").strip()
        if source_credit:
            credit_lines.append(source_credit)
        # A grant-required credit is a licence condition rather than a courtesy,
        # so it is carried in addition to the source-derived courtesy line.
        # Identical text is not repeated.
        attribution = (metadata.attribution or "").strip()
        if attribution and attribution not in credit_lines:
            credit_lines.append(attribution)

        tail = "\n".join(line for line in (hashtag_line, *credit_lines) if line)
        description = "\n\n".join(block for block in (caption, tail) if block)

        # No #Shorts marker is added. Since 15 October 2024 YouTube classifies a
        # Short by aspect ratio and duration alone, and none of its current
        # Shorts pages asks for the tag. The branch that used to append it to
        # the title was already unreachable: _expand_metadata_for_reach ends
        # every YouTube hashtag list with #shorts, which lands in the tail
        # above, so the guard never saw a description without it. The one test
        # covering it built metadata with no hashtags and asserted on the
        # title and description joined together, so it could not tell the two
        # branches apart and reported the dead one as covered.
        return title, description

    @retry(
        retry=retry_if_exception(_is_retryable_exception),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _create_resumable_upload_session(
        self,
        title: str,
        description: str,
        metadata: OptimizedMetadata,
        total_size: int,
        post_disclosure: YouTubePostDisclosure,
    ) -> str:
        """Create the YouTube videos.insert resumable upload session."""

        token = await self._access_token()
        url = self._youtube_url("/videos")
        response = await self._client.post(
            url,
            params={
                "uploadType": "resumable",
                "part": "snippet,status",
            },
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": "video/mp4",
                "X-Upload-Content-Length": str(total_size),
            },
            json={
                "snippet": {
                    "title": title,
                    "description": description,
                    "tags": metadata.tags
                    or [tag.lstrip("#") for tag in metadata.hashtags],
                    "categoryId": self.settings.youtube_category_id,
                    "defaultLanguage": self.settings.youtube_default_language,
                    "defaultAudioLanguage": self.settings.youtube_default_language,
                },
                "status": {
                    "privacyStatus": self.settings.youtube_privacy_status,
                    "selfDeclaredMadeForKids": False,
                    "containsSyntheticMedia": (
                        post_disclosure.contains_synthetic_media
                    ),
                    "license": self.settings.youtube_license,
                    "embeddable": self.settings.youtube_embeddable,
                },
            },
        )
        _raise_for_retryable_status(response)
        response.raise_for_status()

        upload_url = response.headers.get("Location")
        if not upload_url:
            raise ValueError("YouTube resumable upload response missing Location header")
        return upload_url

    async def _upload_video_chunks(self, source_path: Path, upload_url: str) -> str:
        """Stream the local MP4 to YouTube in resumable chunks."""

        total_size = source_path.stat().st_size
        if total_size == 0:
            raise ValueError("rendered video file is empty")

        chunk_size = self.settings.youtube_chunk_size_bytes
        response_payload: dict[str, Any] | None = None

        with source_path.open("rb") as handle:
            start = 0
            stalled_attempts = 0
            while start < total_size:
                await asyncio.to_thread(handle.seek, start)
                chunk = await asyncio.to_thread(handle.read, chunk_size)
                if not chunk:
                    break
                end = start + len(chunk) - 1
                next_offset, response_payload = await self._put_youtube_chunk(
                    upload_url=upload_url,
                    chunk=chunk,
                    content_range=f"bytes {start}-{end}/{total_size}",
                    end=end,
                    total_size=total_size,
                )
                if next_offset < start or next_offset > total_size:
                    raise RuntimeError("YouTube resumable session returned an invalid offset")
                if next_offset == start:
                    # A transport blip can leave the session with nothing new persisted.
                    # Replaying the identical byte range is safe, so retry a bounded number
                    # of times rather than forcing the operator to reconcile a blip.
                    stalled_attempts += 1
                    if stalled_attempts >= YOUTUBE_MAX_STALLED_CHUNK_ATTEMPTS:
                        raise RuntimeError("YouTube resumable session stopped accepting bytes")
                    continue
                stalled_attempts = 0
                start = next_offset

        video_id = (response_payload or {}).get("id")
        if not video_id:
            _offset, response_payload = await self._query_youtube_upload_status(
                upload_url,
                total_size,
            )
            video_id = (response_payload or {}).get("id")
        if not video_id:
            raise ValueError("YouTube upload completed without returning a video id")
        return str(video_id)

    async def _put_youtube_chunk(
        self,
        upload_url: str,
        chunk: bytes,
        content_range: str,
        end: int,
        total_size: int,
    ) -> tuple[int, dict[str, Any]]:
        """Upload one chunk, reconciling ambiguous responses before any replay."""

        token = await self._access_token()
        try:
            response = await self._client.put(
                upload_url,
                content=chunk,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "video/mp4",
                    "Content-Length": str(len(chunk)),
                    "Content-Range": content_range,
                },
            )
        except (httpx.TimeoutException, httpx.TransportError):
            return await self._query_youtube_upload_status(upload_url, total_size)

        if response.status_code in RETRYABLE_HTTP_STATUS_CODES:
            return await self._query_youtube_upload_status(upload_url, total_size)

        if response.status_code == 308:
            return self._youtube_next_offset(response, default=end + 1), {}
        response.raise_for_status()
        return total_size, response.json()

    @retry(
        retry=retry_if_exception(_is_retryable_exception),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _query_youtube_upload_status(
        self,
        upload_url: str,
        total_size: int,
    ) -> tuple[int, dict[str, Any]]:
        """Query persisted bytes in a resumable session without uploading content."""

        token = await self._access_token()
        response = await self._client.put(
            upload_url,
            content=b"",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Length": "0",
                "Content-Range": f"bytes */{total_size}",
            },
        )
        _raise_for_retryable_status(response)
        if response.status_code == 308:
            return self._youtube_next_offset(response, default=0), {}
        response.raise_for_status()
        return total_size, response.json()

    async def _wait_for_youtube_processing(self, video_id: str) -> None:
        """Wait until YouTube reports processing success or a terminal failure."""

        deadline = time.monotonic() + self.settings.youtube_processing_timeout_seconds
        # Processing usually takes minutes, so back off instead of spending a quota
        # unit every configured interval for the whole wait.
        delay = self.settings.youtube_processing_poll_interval_seconds
        while time.monotonic() < deadline:
            token = await self._access_token()
            response = await self._client.get(
                self._youtube_api_url("/videos"),
                params={"part": "status,processingDetails", "id": video_id},
                headers={"Authorization": f"Bearer {token}"},
            )
            _raise_for_retryable_status(response)
            response.raise_for_status()
            payload = response.json()
            items = payload.get("items") if isinstance(payload, dict) else None
            if not isinstance(items, list) or not items or not isinstance(items[0], dict):
                raise ValueError("YouTube status response did not contain the uploaded video")
            details = items[0].get("processingDetails")
            status = (
                str(details.get("processingStatus") or "").casefold()
                if isinstance(details, dict)
                else ""
            )
            if status == "succeeded":
                return
            if status in {"failed", "terminated"}:
                raise RuntimeError(f"YouTube processing ended with status {status}")
            await asyncio.sleep(delay)
            delay = min(delay * 2, YOUTUBE_PROCESSING_POLL_CEILING_SECONDS)
        raise TimeoutError("YouTube video processing did not complete in time")

    @staticmethod
    def _youtube_next_offset(response: httpx.Response, *, default: int) -> int:
        persisted_range = response.headers.get("Range", "")
        if "-" not in persisted_range:
            return default
        try:
            return int(persisted_range.rsplit("-", 1)[1]) + 1
        except ValueError:
            return default

    def _youtube_url(self, path: str) -> str:
        return _credential_api_url(
            self.settings.youtube_upload_base_url,
            path,
            official_host=YOUTUBE_API_HOST,
            settings=self.settings,
        )

    def _youtube_api_url(self, path: str) -> str:
        return _credential_api_url(
            self.settings.youtube_api_base_url,
            path,
            official_host=YOUTUBE_API_HOST,
            settings=self.settings,
        )

    async def _access_token(self) -> str:
        if self._token_source is not None:
            return await self._token_source.access_token()
        token = secret_value(self.settings.youtube_access_token)
        if token is None:
            raise ValueError("YOUTUBE_ACCESS_TOKEN is required for YouTube publishing")
        return token


class TikTokPublisher:
    """Publish approved assets through the TikTok Content Posting API."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: httpx.AsyncClient | None = None,
        token_source: AccessTokenSource | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._client = client or httpx.AsyncClient(timeout=self.settings.request_timeout_seconds)
        self._owns_client = client is None
        self._token_source = token_source
        if self._token_source is None and not self.settings.use_mock_publisher:
            self._token_source = build_access_token_source(
                "tiktok", self.settings, client=self._client
            )

    async def __aenter__(self) -> "TikTokPublisher":
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the owned HTTP client and any owned token source."""

        if self._token_source is not None:
            await self._token_source.aclose()
        if self._owns_client:
            await self._client.aclose()

    async def publish_video(
        self,
        video_path: str,
        metadata: OptimizedMetadata,
        *,
        approved_creator_options: TikTokCreatorOptions | None = None,
        approved_post_consent: TikTokPostConsent | None = None,
        is_first_post: bool = True,
        revalidate_rights: Callable[[], None] | None = None,
        claim_publication: Callable[[], None] | None = None,
    ) -> PublicationResult:
        """Publish a locally rendered video to TikTok via FILE_UPLOAD."""

        if metadata.platform != Platform.TIKTOK:
            raise ValueError("TikTokPublisher requires tiktok metadata")

        caption = self._build_caption(metadata)
        if _utf16_code_unit_length(caption) > TIKTOK_CAPTION_LIMIT:
            raise ValueError("TikTok caption exceeds the 2,200 character limit")

        if self.settings.use_mock_publisher:
            if claim_publication is not None:
                claim_publication()
            await asyncio.sleep(1)
            post_id = f"mock-{uuid4().hex[:12]}"
            if self.settings.tiktok_privacy_level == TikTokPrivacyLevel.SELF_ONLY:
                return PublicationResult(
                    platform=Platform.TIKTOK,
                    visibility=TikTokPrivacyLevel.SELF_ONLY.value,
                    publication_id=f"mock-publish-{uuid4().hex[:12]}",
                )
            return PublicationResult(
                platform=Platform.TIKTOK,
                visibility=self.settings.tiktok_privacy_level.value,
                publication_id=f"mock-publish-{uuid4().hex[:12]}",
                post_id=post_id,
                share_url=f"https://www.tiktok.com/@mock/video/{post_id}",
            )

        if not self.settings.tiktok_publish_enabled:
            raise ValueError(
                "live TikTok publishing is disabled; set TIKTOK_PUBLISH_ENABLED=true "
                "once the FILE_UPLOAD flow is verified with real credentials"
            )
        if approved_post_consent is None or not approved_post_consent.confirmed:
            raise ValueError("live TikTok publishing requires per-run approved post consent")

        enforce_visibility_policy(
            self.settings,
            Platform.TIKTOK,
            is_first_post=is_first_post,
            tiktok_privacy_level=approved_post_consent.privacy_level,
        )
        if approved_creator_options is None:
            raise ValueError("live TikTok publishing requires approved creator options")
        if (
            not self.settings.tiktok_client_audited
            and approved_post_consent.privacy_level != TikTokPrivacyLevel.SELF_ONLY
        ):
            raise ValueError("unaudited TikTok clients may only publish with SELF_ONLY privacy")

        latest_creator_options = await self.fetch_creator_options()
        if latest_creator_options != approved_creator_options:
            raise ValueError(
                "TikTok creator options changed after approval; review is required again"
            )

        source_path = validate_local_video_source(video_path, self.settings)
        video_size = source_path.stat().st_size
        if video_size > TIKTOK_MAX_SINGLE_CHUNK_BYTES:
            raise ValueError("rendered video exceeds the TikTok single-chunk upload limit")

        if revalidate_rights is not None:
            revalidate_rights()
        post_info = self._approved_post_info(
            latest_creator_options,
            approved_post_consent,
        )
        if claim_publication is not None:
            claim_publication()
        payload = await self._initialize_tiktok_upload(
            caption=caption,
            video_size=video_size,
            post_info=post_info,
        )
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        upload_url = data.get("upload_url")
        if not upload_url:
            raise ValueError("TikTok init response missing upload_url")

        await validate_public_source_url(
            str(upload_url),
            resolve_dns=self.settings.provider_upload_dns_validation_enabled,
            allowed_host_suffixes=(
                self.settings.tiktok_upload_host_suffixes
                if self.settings.publisher_allow_test_endpoints
                else TIKTOK_UPLOAD_HOST_SUFFIXES
            ),
        )
        await self._upload_tiktok_file(
            source_path,
            upload_url=str(upload_url),
            video_size=video_size,
        )
        publish_id = self._parse_tiktok_publish_id(data)
        return await self._wait_for_tiktok_result(
            publish_id,
            privacy_level=approved_post_consent.privacy_level,
        )

    async def draft_video(
        self,
        video_path: str,
        metadata: OptimizedMetadata,
        *,
        revalidate_rights: Callable[[], None] | None = None,
        claim_publication: Callable[[], None] | None = None,
    ) -> PublicationResult:
        """Upload to the creator's TikTok inbox instead of publishing.

        Despite the name, this route does not write to Drafts. TikTok stores
        the file and sends the creator an in-app notification; they tap it to
        open the editor and finish the post. Nothing ever appears under
        Profile -> Drafts, so any message that says "drafts" sends them to an
        empty screen and the upload reads as lost.

        The inbox endpoint is not gated behind the Content Posting API audit,
        because a human finishes the post in the app. Verified live on
        2026-08-14: it returned 200 from this unaudited client on the same day
        Direct Post was still refusing with 403.

        What the creator gains in control, the pipeline loses in guarantees.
        TikTok is sent no post_info at all, so the caption, privacy level and
        interaction settings are theirs, and none of the consent machinery that
        binds those choices for a direct post means anything here. The caption
        is still built, and a clip whose licence attribution will not fit is
        still refused - not because TikTok will see it, but because handing over
        a clip that cannot be credited within the caption we show is the same
        breach whether we post it or they do.
        """

        if metadata.platform != Platform.TIKTOK:
            raise ValueError("TikTokPublisher requires tiktok metadata")
        if not self.settings.tiktok_draft_route_enabled:
            raise ValueError(
                "TikTok drafting requires TIKTOK_DRAFT_ROUTE_ENABLED=true"
            )

        caption = self._build_caption(metadata)
        if _utf16_code_unit_length(caption) > TIKTOK_CAPTION_LIMIT:
            raise ValueError("TikTok caption exceeds the 2,200 character limit")

        if self.settings.use_mock_publisher:
            if claim_publication is not None:
                claim_publication()
            await asyncio.sleep(1)
            return PublicationResult(
                platform=Platform.TIKTOK,
                state=PublicationState.DRAFTED,
                visibility="draft",
                publication_id=f"mock-draft-{uuid4().hex[:12]}",
            )

        if not self.settings.tiktok_publish_enabled:
            raise ValueError(
                "live TikTok drafting is disabled; set TIKTOK_PUBLISH_ENABLED=true"
            )

        source_path = validate_local_video_source(video_path, self.settings)
        video_size = source_path.stat().st_size
        if video_size > TIKTOK_MAX_SINGLE_CHUNK_BYTES:
            raise ValueError("rendered video exceeds the TikTok single-chunk upload limit")

        if revalidate_rights is not None:
            revalidate_rights()
        if claim_publication is not None:
            claim_publication()

        payload = await self._initialize_tiktok_draft(video_size=video_size)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        upload_url = data.get("upload_url")
        if not upload_url:
            raise ValueError("TikTok draft init response missing upload_url")

        await validate_public_source_url(
            str(upload_url),
            resolve_dns=self.settings.provider_upload_dns_validation_enabled,
            allowed_host_suffixes=(
                self.settings.tiktok_upload_host_suffixes
                if self.settings.publisher_allow_test_endpoints
                else TIKTOK_UPLOAD_HOST_SUFFIXES
            ),
        )
        await self._upload_tiktok_file(
            source_path,
            upload_url=str(upload_url),
            video_size=video_size,
        )
        publish_id = self._parse_tiktok_publish_id(data)
        return await self._wait_for_tiktok_draft(publish_id)

    async def _initialize_tiktok_draft(self, *, video_size: int) -> dict[str, Any]:
        """Initialize an inbox upload, which carries source_info and nothing else."""

        token = await self._access_token()
        response = await self._client.post(
            self._tiktok_url(self.settings.tiktok_inbox_publish_path),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
            },
            json={
                "source_info": {
                    "source": "FILE_UPLOAD",
                    "video_size": video_size,
                    "chunk_size": video_size,
                    "total_chunk_count": 1,
                }
            },
        )
        response.raise_for_status()
        payload = response.json()
        self._tiktok_data(payload, context="draft initialization")
        return payload

    async def _wait_for_tiktok_draft(self, publish_id: str) -> PublicationResult:
        """Wait for the upload to land in the creator's inbox.

        SEND_TO_USER_INBOX is terminal for this foreground request so approval
        does not stay open while the creator uses the TikTok app. The handoff
        status worker continues polling this publish id afterward and records
        PUBLISH_COMPLETE or FAILED.
        """

        deadline = time.monotonic() + self.settings.tiktok_publish_status_timeout_seconds
        while time.monotonic() < deadline:
            payload = await self._fetch_tiktok_status(publish_id)
            data = self._tiktok_data(payload, context="draft status")
            status = str(data.get("status") or "").upper()
            if status == "FAILED":
                reason = str(data.get("fail_reason") or "unknown")[:120]
                raise RuntimeError(f"TikTok draft upload failed: {reason}")
            if status in {"SEND_TO_USER_INBOX", "PUBLISH_COMPLETE"}:
                return PublicationResult(
                    platform=Platform.TIKTOK,
                    state=PublicationState.DRAFTED,
                    visibility="draft",
                    publication_id=publish_id,
                )
            await asyncio.sleep(self.settings.tiktok_publish_poll_interval_seconds)

        raise TimeoutError("TikTok draft did not reach the creator's inbox in time")

    async def fetch_upload_status(self, publish_id: str) -> dict[str, str | None]:
        """Return a normalized status for a prior upload or Inbox handoff."""

        if not publish_id.strip():
            raise ValueError("TikTok status lookup requires a publish id")
        payload = await self._fetch_tiktok_status(publish_id)
        data = self._tiktok_data(payload, context="publish status")
        status = str(data.get("status") or "").upper()
        post_ids = data.get("publicaly_available_post_id")
        if not isinstance(post_ids, list):
            post_ids = data.get("publicly_available_post_id")
        post_id = str(post_ids[0]) if isinstance(post_ids, list) and post_ids else None
        return {
            "status": status,
            "failure_reason": str(data.get("fail_reason") or "")[:120] or None,
            "post_id": post_id,
        }

    async def fetch_post_share_url(self, post_id: str) -> str:
        """Resolve the canonical URL of a confirmed public TikTok post."""

        if not post_id.strip():
            raise ValueError("TikTok share URL lookup requires a post id")
        return await self._query_tiktok_share_url(post_id)

    async def fetch_creator_options(self) -> TikTokCreatorOptions:
        """Fetch current account permissions that must be shown before consent."""

        if self.settings.use_mock_publisher:
            return TikTokCreatorOptions(
                creator_username="mock",
                creator_nickname="Mock TikTok Account",
                privacy_level_options=[
                    "PUBLIC_TO_EVERYONE",
                    "MUTUAL_FOLLOW_FRIENDS",
                    "SELF_ONLY",
                ],
                comment_disabled=False,
                duet_disabled=False,
                stitch_disabled=False,
                max_video_post_duration_sec=600,
            )
        payload = await self._fetch_tiktok_creator_info()
        data = self._tiktok_data(payload, context="creator info")
        creator_options = {
            field_name: data[field_name]
            for field_name in TikTokCreatorOptions.model_fields
            if field_name in data
        }
        return TikTokCreatorOptions.model_validate(creator_options)

    def _build_caption(self, metadata: OptimizedMetadata) -> str:
        """Delegate so the draft route and the publish route cannot drift."""

        return build_tiktok_caption(metadata)

    async def _initialize_tiktok_upload(
        self,
        caption: str,
        video_size: int,
        post_info: dict[str, Any],
    ) -> dict[str, Any]:
        """Initialize a TikTok publish request for a locally uploaded MP4."""

        token = await self._access_token()
        request_payload = {
            "post_info": {"title": caption, **post_info},
            "source_info": {
                "source": "FILE_UPLOAD",
                "video_size": video_size,
                "chunk_size": video_size,
                "total_chunk_count": 1,
            },
        }
        response: httpx.Response | None = None
        for attempt in range(3):
            response = await self._client.post(
                self._tiktok_url(self.settings.tiktok_publish_path),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json; charset=UTF-8",
                },
                json=request_payload,
            )
            if response.status_code != 429 or attempt == 2:
                break
            retry_after = response.headers.get("Retry-After", "1")
            try:
                delay = min(30.0, max(1.0, float(retry_after)))
            except ValueError:
                delay = float(2**attempt)
            await asyncio.sleep(delay)
        if response is None:
            raise RuntimeError("TikTok upload initialization returned no response")
        response.raise_for_status()
        payload = response.json()
        self._tiktok_data(payload, context="publish initialization")
        return payload

    @retry(
        retry=retry_if_exception(_is_retryable_exception),
        wait=wait_exponential(multiplier=1, min=2, max=20),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _fetch_tiktok_creator_info(self) -> dict[str, Any]:
        token = await self._access_token()
        response = await self._client.post(
            self._tiktok_url(self.settings.tiktok_creator_info_path),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
            },
        )
        _raise_for_retryable_status(response)
        response.raise_for_status()
        return response.json()

    def _approved_post_info(
        self,
        creator_options: TikTokCreatorOptions,
        consent: TikTokPostConsent,
    ) -> dict[str, Any]:
        privacy_level = consent.privacy_level
        if privacy_level not in creator_options.privacy_level_options:
            raise ValueError(
                "configured TikTok privacy level is not available for this account"
            )
        return {
            "privacy_level": privacy_level.value,
            "disable_comment": (
                creator_options.comment_disabled
                or not consent.allow_comment
            ),
            "disable_duet": (
                creator_options.duet_disabled or not consent.allow_duet
            ),
            "disable_stitch": (
                creator_options.stitch_disabled
                or not consent.allow_stitch
            ),
            "brand_organic_toggle": consent.brand_organic_toggle,
            "brand_content_toggle": consent.brand_content_toggle,
            "is_aigc": consent.ai_generated_content,
        }

    @retry(
        retry=retry_if_exception(_is_retryable_exception),
        wait=wait_exponential(multiplier=1, min=1, max=30),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _upload_tiktok_file(
        self,
        source_path: Path,
        upload_url: str,
        video_size: int,
    ) -> None:
        """PUT the whole MP4 to the pre-signed TikTok upload URL (single chunk)."""

        content = await asyncio.to_thread(source_path.read_bytes)
        # upload_url is pre-signed; it must NOT carry the bearer Authorization header.
        upload_timeout = httpx.Timeout(
            timeout=self.settings.request_timeout_seconds,
            write=self.settings.tiktok_upload_timeout_seconds,
        )
        response = await self._client.put(
            upload_url,
            content=content,
            headers={
                "Content-Type": "video/mp4",
                "Content-Length": str(video_size),
                "Content-Range": f"bytes 0-{video_size - 1}/{video_size}",
            },
            timeout=upload_timeout,
        )
        _raise_for_retryable_status(response)
        response.raise_for_status()

    def _parse_tiktok_publish_id(self, data: dict[str, Any]) -> str:
        publish_id = data.get("publish_id") or data.get("publishId")
        if publish_id:
            return str(publish_id)

        raise ValueError("TikTok publish response missing publish_id")

    async def _wait_for_tiktok_result(
        self,
        publish_id: str,
        *,
        privacy_level: TikTokPrivacyLevel,
    ) -> PublicationResult:
        """Wait for terminal processing; resolve a share URL only for public posts."""

        deadline = time.monotonic() + self.settings.tiktok_publish_status_timeout_seconds
        while time.monotonic() < deadline:
            payload = await self._fetch_tiktok_status(publish_id)
            data = self._tiktok_data(payload, context="publish status")
            status = str(data.get("status") or "").upper()
            if status == "FAILED":
                reason = str(data.get("fail_reason") or "unknown")[:120]
                raise RuntimeError(f"TikTok publication failed: {reason}")

            if (
                status == "PUBLISH_COMPLETE"
                and privacy_level == TikTokPrivacyLevel.SELF_ONLY
            ):
                return PublicationResult(
                    platform=Platform.TIKTOK,
                    visibility=privacy_level.value,
                    publication_id=publish_id,
                )

            post_ids = data.get("publicaly_available_post_id")
            if not isinstance(post_ids, list):
                post_ids = data.get("publicly_available_post_id")
            if isinstance(post_ids, list) and post_ids:
                post_id = str(post_ids[0])
                share_url = await self._query_tiktok_share_url(post_id)
                return PublicationResult(
                    platform=Platform.TIKTOK,
                    visibility=privacy_level.value,
                    publication_id=publish_id,
                    post_id=post_id,
                    share_url=share_url,
                )

            await asyncio.sleep(self.settings.tiktok_publish_poll_interval_seconds)

        raise TimeoutError("TikTok publication did not become publicly available in time")

    @retry(
        retry=retry_if_exception(_is_retryable_exception),
        wait=wait_exponential(multiplier=1, min=2, max=20),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _fetch_tiktok_status(self, publish_id: str) -> dict[str, Any]:
        token = await self._access_token()
        response = await self._client.post(
            self._tiktok_url(self.settings.tiktok_publish_status_path),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
            },
            json={"publish_id": publish_id},
        )
        _raise_for_retryable_status(response)
        response.raise_for_status()
        return response.json()

    @retry(
        retry=retry_if_exception(_is_retryable_exception),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        stop=stop_after_attempt(3),
        reraise=True,
    )
    async def _query_tiktok_share_url(self, post_id: str) -> str:
        token = await self._access_token()
        response = await self._client.post(
            self._tiktok_url(self.settings.tiktok_video_query_path),
            params={"fields": "id,share_url"},
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=UTF-8",
            },
            json={"filters": {"video_ids": [post_id]}},
        )
        _raise_for_retryable_status(response)
        response.raise_for_status()
        payload = response.json()
        data = self._tiktok_data(payload, context="video query")
        videos = data.get("videos") if isinstance(data, dict) else None
        if not isinstance(videos, list) or not videos or not isinstance(videos[0], dict):
            raise ValueError("TikTok video query returned no confirmed post")
        share_url = videos[0].get("share_url")
        if not isinstance(share_url, str) or not share_url.startswith("https://"):
            raise ValueError("TikTok video query returned no valid share URL")
        return share_url

    @staticmethod
    def _tiktok_data(payload: dict[str, Any], *, context: str) -> dict[str, Any]:
        error = payload.get("error") if isinstance(payload, dict) else None
        if isinstance(error, dict):
            code = str(error.get("code") or "ok")
            if code.casefold() != "ok":
                raise RuntimeError(f"TikTok {context} failed with code {code[:80]}")
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise ValueError(f"TikTok {context} response did not contain data")
        return data

    def _tiktok_url(self, path: str) -> str:
        return _credential_api_url(
            self.settings.tiktok_api_base_url,
            path,
            official_host=TIKTOK_API_HOST,
            settings=self.settings,
        )

    async def _access_token(self) -> str:
        if self._token_source is not None:
            return await self._token_source.access_token()
        token = secret_value(self.settings.tiktok_access_token)
        if token is None:
            raise ValueError("TIKTOK_ACCESS_TOKEN is required for TikTok publishing")
        return token


class PublishingService:
    """Dispatch approved rendered assets to one or more publishing platforms."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._client = client or httpx.AsyncClient(timeout=self.settings.request_timeout_seconds)
        self._owns_client = client is None

    async def __aenter__(self) -> "PublishingService":
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Close the owned HTTP client."""

        if self._owns_client:
            await self._client.aclose()

    async def dispatch_to_platforms(
        self,
        asset: RenderedAsset,
        metadata: OptimizedMetadata,
        platforms: list[Platform],
        *,
        tiktok_creator_options: TikTokCreatorOptions | None = None,
        tiktok_post_consent: TikTokPostConsent | None = None,
        youtube_channel_identity: YouTubeChannelIdentity | None = None,
        youtube_post_disclosure: YouTubePostDisclosure | None = None,
        is_first_post_for: Callable[[Platform], bool] | None = None,
        revalidate_rights: Callable[[], None] | None = None,
        before_external_side_effect: Callable[[Platform], None] | None = None,
    ) -> dict[Platform, PublicationResult]:
        """Publish one locally rendered asset concurrently to the requested platforms."""

        if asset.output_path is None:
            raise ValueError("RenderedAsset.output_path is required for publishing")
        if asset.error_message:
            raise ValueError("cannot publish a RenderedAsset with an error_message")
        if not platforms:
            return {}

        video_path = asset.output_path
        if not self.settings.use_mock_publisher:
            source_path = validate_local_video_source(video_path, self.settings)
            require_matching_sha256(source_path, asset.content_sha256)

        unique_platforms = list(dict.fromkeys(platforms))
        tasks = [
            self._publish_to_platform(
                platform=platform,
                video_path=video_path,
                metadata=metadata,
                tiktok_creator_options=tiktok_creator_options,
                tiktok_post_consent=tiktok_post_consent,
                youtube_channel_identity=youtube_channel_identity,
                youtube_post_disclosure=youtube_post_disclosure,
                is_first_post=(
                    True if is_first_post_for is None else is_first_post_for(platform)
                ),
                revalidate_rights=revalidate_rights,
                before_external_side_effect=before_external_side_effect,
            )
            for platform in unique_platforms
        ]
        results = await asyncio.gather(*tasks)
        return dict(results)

    async def _publish_to_platform(
        self,
        platform: Platform,
        video_path: str,
        metadata: OptimizedMetadata,
        tiktok_creator_options: TikTokCreatorOptions | None,
        tiktok_post_consent: TikTokPostConsent | None,
        youtube_channel_identity: YouTubeChannelIdentity | None,
        youtube_post_disclosure: YouTubePostDisclosure | None,
        *,
        is_first_post: bool = True,
        revalidate_rights: Callable[[], None] | None = None,
        before_external_side_effect: Callable[[Platform], None] | None = None,
    ) -> tuple[Platform, PublicationResult]:
        platform_metadata = metadata.model_copy(update={"platform": platform})

        if platform == Platform.YOUTUBE_SHORTS:
            if youtube_post_disclosure is None:
                raise ValueError(
                    "YouTube dispatch requires a per-run disclosure decision"
                )
            publisher = YouTubeShortsPublisher(
                settings=self.settings,
                client=self._client,
            )
            return platform, await publisher.publish_short(
                video_path,
                platform_metadata,
                approved_channel_identity=youtube_channel_identity,
                post_disclosure=youtube_post_disclosure,
                is_first_post=is_first_post,
                revalidate_rights=revalidate_rights,
                claim_publication=(
                    None
                    if before_external_side_effect is None
                    else lambda: before_external_side_effect(platform)
                ),
            )

        if platform == Platform.TIKTOK:
            publisher = TikTokPublisher(
                settings=self.settings,
                client=self._client,
            )
            if self.settings.tiktok_draft_route_enabled:
                return platform, await publisher.draft_video(
                    video_path,
                    platform_metadata,
                    revalidate_rights=revalidate_rights,
                    claim_publication=(
                        None
                        if before_external_side_effect is None
                        else lambda: before_external_side_effect(platform)
                    ),
                )
            return platform, await publisher.publish_video(
                video_path,
                platform_metadata,
                approved_creator_options=tiktok_creator_options,
                approved_post_consent=tiktok_post_consent,
                is_first_post=is_first_post,
                revalidate_rights=revalidate_rights,
                claim_publication=(
                    None
                    if before_external_side_effect is None
                    else lambda: before_external_side_effect(platform)
                ),
            )

        raise ValueError(f"unsupported publishing platform: {platform}")


def build_tiktok_caption(metadata: OptimizedMetadata) -> str:
    """Join the caption exactly as TikTok would receive it.

    Module-level because the draft route never sends this to TikTok - the
    creator pastes it in the app - so the approval message has to show the
    same string the publisher would have posted. Two implementations would
    drift, and the one the human sees is the one that matters here.
    """

    # One line of copy, a blank line, then the hashtags on their own line.
    # Running the tags inline behind the copy pushes the hook out of the single
    # line TikTok shows before the "more" tap; kept apart, the hook owns it.
    caption = " ".join(metadata.caption.split())
    hashtag_line = " ".join(dict.fromkeys(metadata.hashtags))
    caption = "\n\n".join(block for block in (caption, hashtag_line) if block)
    if not metadata.attribution:
        return caption
    caption = f"{caption}\n{metadata.attribution}".strip()
    if _utf16_code_unit_length(caption) > TIKTOK_CAPTION_LIMIT:
        # The credit is a licence condition, so refuse the post rather than
        # trimming the attribution away to fit TikTok's caption limit.
        raise ValueError("TikTok caption cannot fit the required source attribution")
    return caption


def validate_local_video_source(output_path: str, settings: Settings) -> Path:
    """Validate a locally rendered video file before approval or publishing.

    Containment (resolve + is_relative_to the render output dir) rejects path
    traversal and symlink escapes: a symlink inside the runs directory pointing
    at an outside file resolves to a path outside the root and is refused.
    """

    raw_root = settings.render_output_dir.expanduser()
    if raw_root.is_symlink():
        raise ValueError("render output directory must not be a symlink")
    root = raw_root.resolve()
    resolved = Path(output_path).resolve()

    if not resolved.is_relative_to(root):
        raise ValueError("rendered video path escapes the configured render output directory")
    if not resolved.is_file():
        raise ValueError("rendered video path is not an existing regular file")

    size = resolved.stat().st_size
    if size == 0:
        raise ValueError("rendered video file is empty")
    if size > settings.publisher_max_video_bytes:
        raise ValueError("rendered video exceeds the configured maximum size")
    if resolved.suffix.lower() != ".mp4":
        raise ValueError("rendered video must be an .mp4 file")

    return resolved
