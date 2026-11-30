---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# TikTok Direct Post App Review Payload

> Note: examples in this document come from the tennis version (AlcarazAttackPipeline) that Six Star was adapted from.

## Current review status

**BLOCKED - do not represent the current build as audit-compliant.**

The repository has a strong human approval and integrity boundary, but TikTok's
published Content Sharing Guidelines list two current product characteristics
as unacceptable for audited Direct Post access:

1. Arbitrary copying of content from other platforms.
2. A private/internal utility used to upload to accounts controlled by the
   operator or their team.

Public Direct Post must remain disabled unless the product changes to a
creator-facing tool for creator-supplied original or otherwise eligible content
and satisfies every UI requirement below.

Official references:

- https://developers.tiktok.com/docs/en/content-sharing-guidelines
- https://developers.tiktok.com/doc/app-review-guidelines/
- https://developers.tiktok.com/doc/content-posting-api-get-started/
- https://developers.tiktok.com/docs/en/content-posting-api-reference-direct-post

The pipeline now enforces this conclusion in preflight: every TikTok destination
in this graph is cross-platform repurposing, so Direct Post is refused even if
`TIKTOK_CLIENT_AUDITED=true`. The verified Inbox handoff remains available. A
future Direct Post product must be a separate creator-original workflow; an
environment flag cannot reclassify this route.

## Technical architecture

The creator reviews the exact encoded video in Telegram before any publish API
request. The graph pauses with LangGraph `interrupt()`. Its payload includes:

```json
{
  "render_id": "opaque-render-id",
  "content_sha256": "sha256-of-the-exact-mp4",
  "approval_sha256": "sha256-of-video-metadata-and-post-options",
  "source_platform": "youtube_shorts",
  "destination_platform": "tiktok",
  "origin_account": "rights-cleared-account",
  "source_id": "provider-source-id",
  "brief_summary": "creator-visible exact post details"
}
```

`approval_sha256` is computed from the destination platform, encoded-video
digest, title/caption/tags, TikTok creator options, per-run consent selections,
and destination identity. The worker accepts only a strict Boolean decision
carrying both exact digests. Any mismatch fails closed.

The Telegram callback contains only an unguessable approval ID. It never
contains a file path, token, metadata blob, or reusable authorization. The
server resolves that ID against the paused checkpoint and verifies the MP4 hash
again before resuming. Rejections are persisted before the graph exits.

Before upload, the publisher re-queries creator information and compares the
current account and allowed options with the approved values. It uses idempotent
publication records and polls provider status. Unknown outcomes are recorded as
uncertain and are never retried automatically.

## Human review sequence

1. Creator supplies or selects an authorized source.
2. Local quality and rights checks complete.
3. Renderer produces one immutable MP4 and computes SHA-256.
4. Metadata and destination options are prepared.
5. Graph pauses before publication.
6. Telegram sends the exact video plus account, privacy, interactions,
   commercial disclosures, metadata, and music-usage confirmation.
7. Creator adds feedback and rejects, or explicitly approves.
8. Worker verifies both digests and resumes the exact checkpoint.
9. Publisher revalidates creator information and uploads.
10. Provider status and publication identity are written to the ledger.

## Requirement matrix

| TikTok requirement | Current evidence | Status |
| --- | --- | --- |
| Exact video preview | Telegram uploads the hashed render | Implemented |
| Explicit consent before upload | LangGraph interrupt and Approve callback | Implemented |
| Bind consent to exact media | `content_sha256` validation | Implemented |
| Bind consent to exact settings | `approval_sha256` validation | Implemented |
| Creator-info recheck | Re-queried before upload | Implemented |
| No automatic retry after uncertain result | Publication ledger blocks it | Implemented |
| Caption editable in creator UI | Static generated summary | Missing |
| Privacy manually selected, no default | Environment-selected | Missing |
| Interactions initially unchecked | Environment-selected | Missing |
| Unavailable options visibly disabled | Summary only | Missing |
| Commercial-content controls/declarations | Values shown, not interactively selected | Partial |
| AI-generated-content disclosure | `is_aigc` is approval-bound and sent in `post_info` | Implemented |
| Public creator-facing product | Private operator tool | Blocked |
| Original/eligible creator content use case | Cross-platform repurposing is supported | Blocked |
| Public website with active policy links | `https://roy-elia.github.io/alcaraz-attack-policies/` | Implemented |

## Required product changes before submission

Build a verified HTTPS creator review screen. Telegram may notify the creator,
but the screen must:

1. Show the exact video preview and editable caption.
2. Fetch current `creator_info`.
3. Start privacy unset and require a manual selection from the returned options.
4. Start comments, duet, and stitch unchecked; disable unavailable controls.
5. Present commercial-content and AI-generated-content controls.
6. Present the required music and branded-content declarations.
7. Recompute the approval digest after final selections.
8. Store reviewer identity, decision time, consent-text version,
   creator-info timestamp/log ID, and append-only status history.

The public site and active policy links are deployed. It must still be expanded
to describe a broad creator-facing use case and provide a review demo using
creator-supplied original content. Request `video.list` wherever post-query
verification is used. Until a separate eligible product exists, keep:

```dotenv
TIKTOK_CLIENT_AUDITED=false
TIKTOK_PRIVACY_LEVEL=SELF_ONLY
ALLOW_PUBLIC_POSTS=false
TIKTOK_DRAFT_ROUTE_ENABLED=true
```

## Suggested review demonstration

Record one continuous demo showing sign-in, original-video selection, video
preview, editable metadata, manual privacy selection, unchecked interactions,
disclosures, consent, explicit approval, upload progress, provider completion,
and the resulting TikTok post. Include a redacted request trace, commit hash,
test report, policy URLs, and a digest manifest for the demonstrated asset.
