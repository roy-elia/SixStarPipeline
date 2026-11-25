---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Alcaraz Attack Pipeline Privacy Policy

Effective date: September 11, 2026

Alcaraz Attack Pipeline is a private content-management and publishing tool run
by a single operator on their own machine. This policy explains the information
it handles — both for the connected publishing account and for the third-party
material the pipeline reads.

## Information handled

**Connected account.** The basic TikTok or YouTube profile information and
account identifier returned by the platform, OAuth access and refresh tokens, the
videos and captions selected for publishing, and publishing results.

The service requests permissions for account connection, content posting,
channel identity checks, and read-only analytics for posts it owns. Optional
playlist filing is disabled by default and requests a separate permission only
when the operator enables that feature. The exact Google scopes and their uses
are listed in `google-oauth-verification.md`. It does not sell personal
information or use connected account data for targeted advertising.

**Third-party creators.** The pipeline reads publicly listed videos from source
accounts the operator has named. It records the creator's public account handle,
the source platform, and public metadata about the account's recent videos —
candidate counts, tennis-relevant candidate counts, and the highest view count
seen — plus health and relevance labels, timestamps, and failure reason codes. It
does not collect private profile data, contact details, follower lists, or
anything not visible on the public listing.

**Publication history.** Each publishing attempt is recorded against the source
it came from: source platform, source key, source video id, originating account
handle, the generated hook and title, duration, the render and content digests,
the destination platform, the resulting post id and URL, and the outcome. These
records exist to prevent the same source video from being published twice.

**Engagement metrics.** For published videos, the pipeline stores periodic
performance snapshots of the operator's own posts: video id, views, likes,
comments, estimated minutes watched, average view duration and percentage, and
subscribers gained, each tied back to the source video and originating handle.

**Reviewer messages.** Approval happens over Telegram. The pipeline stores the
reviewer's written feedback text after sanitization, the quality categories
derived from it, the approve/reject decision, and the mapping between Telegram
message identifiers and the render under review. Raw reviewer prose is never
inserted into prompts, commands, API URLs, or publish payloads.

**Operational records.** Run artifact directories, rendered video files, audit
event logs, budget and queue records, and LangGraph checkpoint databases needed to
resume or diagnose a run.

## How information is used

Information is used to authenticate the connected account, decide which public
source videos are worth processing, prepare and submit authorized content, report
publishing status, prevent duplicate or unauthorized publication, improve future
source ranking and metadata from the operator's own review decisions, and
maintain the security and reliability of the pipeline.

## Where information is stored

Everything above is stored locally, on the operator's own machine. The ledgers are
private SQLite databases under the project's `runs/` directory, created with
owner-only file permissions. Refreshable OAuth tokens live in an owner-only
token vault under `runs/.secrets/`; client credentials live in a `.env` file.
Both locations are excluded from the source-code repository. There is no hosted
backend and no shared database.

Information is shared with TikTok or YouTube only as needed to authenticate the
account and perform requested publishing operations, and with Telegram to deliver
the approval message to the operator's own chat. Optional components — a rented
GPU host for watermark removal — receive only bounded image crops and masks;
source audio, full videos, platform tokens, and publishing credentials never
leave the operator's machine.

Encrypted backups of this state can be created with AES-256-GCM; the encryption
key is held by the operator.

## YouTube API Services

The YouTube integration uses YouTube API Services. By connecting a YouTube
account or using the integration, the account holder also agrees to the
[YouTube Terms of Service](https://www.youtube.com/t/terms). Google's handling
of data is described in the
[Google Privacy Policy](https://policies.google.com/privacy). The account holder
can review or remove the app's Google permissions at
[Google Account security permissions](https://security.google.com/settings/security/permissions).

## Retention and deletion

Some records are pruned automatically. The defaults, all operator-configurable:

| Record | Setting | Default |
| --- | --- | --- |
| Rendered video output directories | `RENDER_OUTPUT_RETENTION_DAYS` | 3 days |
| Approved but unpublished candidates | `CANDIDATE_QUEUE_RETENTION_DAYS` | 7 days |
| Run artifact directories and audit trail | `AUDIT_RETENTION_DAYS` | 30 days |
| Telegram reviewer feedback | `REVIEWER_FEEDBACK_RETENTION_DAYS` | 365 days |
| Non-statistical YouTube API data | lifecycle reconciliation | refreshed or deleted within 30 days |
| YouTube API statistics | lifecycle reconciliation | 30 days by default; up to 36 months only after the applicable Additional Policy acceptance and recurring authorization/video checks |
| YouTube data after revocation or a deletion request | revoke-and-delete workflow | within 7 days |

Raw API-provided counts may be stored for the permitted period. Ratios, scores,
rankings, experiment winners, and other independently calculated YouTube metrics
are disabled until Google accepts the applicable Analytics and Reporting
Additional Policy. When enabled, the product labels them as independently
calculated and not supplied by YouTube.

The account holder can revoke Google access through the security-permissions
link above. The operator can also run the documented
`youtube_data_lifecycle.py revoke-and-delete` workflow, which revokes the token,
removes the local YouTube
OAuth record, and deletes locally stored YouTube API performance and experiment
data. Requests sent through the contact method below are completed within seven
days. Source-account and publication provenance that did not come from the
connected user's YouTube API account may be retained where needed to prevent an
unauthorized or duplicate publication; it is not used to reconstruct deleted
YouTube account data.

## Security

Reasonable technical and organizational safeguards are used, including restricted
credentials, owner-only file permissions on private state, private configuration,
authorization checks on every approval, and disabled-by-default live publishing.
No system can guarantee absolute security.

## Children

The service is not directed to children and is not intended to collect personal
information from children.

## Changes and contact

This policy may be updated when the service or applicable platform requirements
change. Questions, removal requests, or deletion requests may be submitted through
the project operator's GitHub profile: https://github.com/roy-elia
