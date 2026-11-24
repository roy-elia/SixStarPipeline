---
owner: roy-elia
status: active
last_updated: 2026-11-23
source_of_truth: local
tags: []
---
# Creator-original pilot

This is a separate five-video product test for footage supplied or recorded by
the creator. It does not change the current cross-platform repurposing routes,
their rights allowlist, or TikTok's Inbox-only delivery.

## Required inputs

- Five vertical source videos the creator owns or is authorized to publish.
- Written confirmation covering the footage, audio, likenesses and requested
  destination accounts.
- A short factual brief for each video: people, event, date, intended audience
  and any claims that must be avoided.
- A named operator who will review every render and finish TikTok Inbox uploads.

Do not start the pilot until all four inputs exist. Missing rights or factual
context is a stop, not a creative prompt.

## Fixed experiment

Use the existing local renderer, Telegram approval, YouTube publisher and TikTok
Inbox handoff. Keep one editing hypothesis fixed across all five videos so the
result is interpretable: a concise source-grounded opening callout followed by
the complete moment, with the existing subscribe cue unchanged.

For each video, record before rendering:

| Field | Required value |
| --- | --- |
| Pilot ID | Stable ID shared by render, approval and performance records |
| Rights evidence | Location and reviewer confirmation |
| Source checksum | SHA-256 of the supplied file |
| Factual brief | Approved names, event and prohibited claims |
| Destinations | YouTube, TikTok Inbox, or both |
| Variant | `creator-original-v1` |

## Execution gates

1. Probe resolution, duration, frame rate and audio with the existing source
   analyzer. Reject a file that cannot meet the normal output checks.
2. Render once through the current bounded retry path. Record render time,
   retries and output validation.
3. Send the exact MP4 and metadata to Telegram. No approval means no upload.
4. Publish the approved YouTube upload through the existing channel check.
5. Send TikTok through Inbox and require the operator to verify caption,
   visibility and final publication in the mobile app.
6. Collect settled 72-hour YouTube metrics before interpreting the result.

## Decision after five videos

Report, but do not auto-tune from, the five outcomes:

- percentage of renders that complete and render p95;
- approval, rejection and revision counts;
- 72-hour average view percentage and subscriber conversion;
- TikTok Inbox completion time and missed handoffs;
- factual, rights or output-validation errors.

Continue only if all rights and approval gates were followed, no factual or
publication error occurred, TikTok handoffs were completed, and the result is
operationally affordable. The existing 75% retention and 0.06% subscriber
conversion targets may be shown as references, but five posts are a pilot sample,
not enough evidence to declare a winning format or automate source preference.
