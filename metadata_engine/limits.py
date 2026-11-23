"""YouTube metadata limits and API costs, in one place.

Each value is taken from Google's documentation as read on 2026-10-15. Re-check
the source before changing one; the comment names it.
"""

from __future__ import annotations

# https://developers.google.com/youtube/v3/docs/videos  (snippet.title)
TITLE_MAX_CHARS = 100
# https://developers.google.com/youtube/v3/docs/videos  (snippet.description):
# the limit is in UTF-8 bytes, not characters.
DESCRIPTION_MAX_BYTES = 5000
# Title and description may contain any valid UTF-8 except these two.
FORBIDDEN_TEXT_CHARS = frozenset("<>")
# https://developers.google.com/youtube/v3/docs/videos  (snippet.tags[]): the
# whole list is capped at 500 characters, commas between items count, and a
# tag containing a space is counted as if wrapped in quotation marks.
TAGS_MAX_TOTAL_CHARS = 500
# https://support.google.com/youtube/answer/6390658: with more than 60
# hashtags YouTube ignores every hashtag on the video. Up to three appear above
# the title.
HASHTAGS_IGNORED_ABOVE = 60
HASHTAGS_SHOWN_ABOVE_TITLE = 3

# https://support.google.com/youtube/answer/15424877: Shorts may be up to three
# minutes long for videos uploaded on or after 2024-10-15. The API has no Shorts
# flag, so duration is the only signal available.
SHORTS_MAX_SECONDS = 180

# https://developers.google.com/youtube/v3/determine_quota_cost
DEFAULT_DAILY_QUOTA = 10_000
QUOTA_COST = {
    "channels.list": 1,
    "playlistItems.list": 1,
    "videos.list": 1,
    # search.list costs 1 unit but is additionally limited to its own bucket of
    # 100 calls a day. It is only used by the opt-in discovery pass.
    "search.list": 1,
}
SEARCH_DAILY_CALL_CAP = 100
# videos.list and playlistItems.list accept at most 50 ids/results per call.
API_PAGE_SIZE = 50


def tags_field_length(tags: list[str]) -> int:
    """Length of the tags field as the YouTube API counts it."""

    if not tags:
        return 0
    counted = sum(len(tag) + (2 if " " in tag else 0) for tag in tags)
    return counted + len(tags) - 1
