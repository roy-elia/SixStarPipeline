---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# YouTube Analytics and Reporting compliance audit

> Note: examples in this document come from the tennis version (AlcarazAttackPipeline) that Six Star was adapted from.

Submit this only through Google's official YouTube API Services audit process.
The operator must confirm every account, legal, and contact field; repository
automation must not submit it.

Official form:
https://support.google.com/youtube/contact/yt_api_form?hl=en

In section 5, select **Analytics & Reporting**. This is the use case that asks
Google to review the application's additional derived metrics and extended
storage. Do not select a different use case merely to avoid the review. The
additional policy took effect on June 1, 2026; keep the feature flag false until
Google accepts this use case in writing.

Before starting the form, the operator must supply the request type (additional
quota or a requested re-audit), full legal name, legal/contact address, business
classification, expected API volume, and the required public-page and product
screenshots. The form also requires the operator to personally acknowledge the
additional derived-metric and data-storage terms. Do not infer those fields from
repository data or unrelated account records.

## Product statement

Alcaraz Attack Pipeline is a single-operator local publishing tool for one
owner-controlled channel. It stores bounded raw performance observations for
videos published by the tool. It does not sell Google user data, serve ads from
that data, expose a public analytics product, or combine user data across
unrelated accounts.

The application can independently calculate subscriber conversion, relative
lift, weighted retention, composite quality scores, source-account tie-breakers,
and creative-experiment winners. All of those outputs are fail-closed behind
`YOUTUBE_DERIVED_METRICS_COMPLIANCE_ACCEPTED=false`. Before written acceptance,
the product retains raw API-provided counts only for the default 30-day window
and displays no derived result or derived optimization guidance. After
acceptance, each derived output is labelled “Independently calculated; not
supplied by YouTube” and retained for no more than 36 months, subject to
recurring authorization and video-existence checks.

The requested independent calculations use only YouTube Analytics and YouTube
Data API values for the owner's channel. They are not merged with data from
another platform or an unrelated channel:

- subscriber conversion: subscribers gained divided by views;
- relative lift: a cohort value compared with its eligible baseline;
- weighted retention: view-weighted average percentage viewed;
- composite quality and source scores: bounded combinations of those accepted
  ratios and API-provided counts;
- creative winner: the highest eligible score after the configured sample and
  settling-period requirements.

Every independently calculated field is distinguishable from an API-provided
value by the label “Independently calculated; not supplied by YouTube.”

## Form answer sheet

Use these repository-verifiable answers, adjusting only if the submitted build
has changed:

- Users: one operator and one owner-controlled YouTube channel; no public
  analytics customers and no resale of API data.
- Purpose: upload operator-approved Shorts, confirm the destination channel,
  collect bounded post-publication performance observations, and improve the
  operator's own future edits.
- APIs: YouTube Data API v3 and YouTube Analytics API. The product does not use
  scraping as a substitute for these APIs.
- Data recipients: the operator only. Runtime data remains on the operator's
  Mac and is not sold, licensed, or used for advertising profiles.
- Derived-metric request: only the five calculations listed above, for this
  owned-channel analytics use case.
- Retention: API statistics and accepted derived observations for at most 36
  months after acceptance. Titles, names, descriptions, comments, and other
  non-statistical API data remain on the 30-day refresh/delete cycle.
- Deletion and validity: authorization and video existence are revalidated at
  least every 30 days; unavailable or unauthorized video data is removed.
- Current enforcement: all derived reports, rankings, experiment winners, and
  optimization guidance are suppressed while
  `YOUTUBE_DERIVED_METRICS_COMPLIANCE_ACCEPTED=false`.

The operator must enter the Google Cloud project number, API client ID, public
URLs, legal entity, address, contact information, user count, and quota figures
from the submitted project. Leave no placeholder in the final form, and do not
copy values from a different Cloud project.

## Evidence to attach

- The commit used for the audit demo and a clean targeted test receipt.
- The public homepage, Privacy Policy, and Terms of Service.
- A redacted OAuth authorization URL containing only the three default scopes.
- A continuous demo of account authorization, channel identity confirmation,
  Telegram review, digest-bound approval, private upload, processing completion,
  raw performance collection, and the blocked derived-metric views.
- A second local-only demo setting the compliance attestation true to show the
  independent-calculation label. Do not deploy that setting before acceptance.
- `youtube_data_lifecycle.py audit` and a dry-run `reconcile` receipt showing the
  30-day retention window, authorization check, and video-existence check.
- Tests covering `youtube_performance`, `creative_experiments`,
  `source_scorecard`, `youtube_data_lifecycle`, OAuth, and publisher payloads.

Record the submission date, submitted Cloud project number, selected use case,
evidence archive checksum, and Google case/reference number in a private audit
record. Do not put OAuth credentials, tokens, unredacted IDs, legal contact
details, or the evidence archive in Git.

## Acceptance and deployment

Archive Google's written acceptance with the audit evidence. Then set
`YOUTUBE_DERIVED_METRICS_COMPLIANCE_ACCEPTED=true`, restart the performance and
pipeline LaunchAgents, run `operations.py status`, and verify that every derived
view carries the independent-calculation label. If acceptance is withdrawn or
the product changes beyond the submitted use, set the flag false immediately;
raw collection can continue while every derived output becomes unavailable.
