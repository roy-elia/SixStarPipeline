---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Google OAuth scope verification

> Note: examples in this document come from the tennis version (AlcarazAttackPipeline) that Six Star was adapted from.

Current as of 2026-09-12. The OAuth audience is in Production and the existing
token is healthy. Google refused the completed scope-verification submission
because the truthful pre-submission answer is “Personal use only.” That is not a
form problem: this is one local operator using one owner-controlled channel, and
Google does not review Production personal-use apps.

Keep `YOUTUBE_OAUTH_PERSONAL_USE_ONLY=true` and
`YOUTUBE_OAUTH_SCOPE_VERIFICATION_COMPLETE=false`. Personal use makes the
verification action inapplicable; it does not make the scopes approved. Do not
move back to Testing: its authorizations expire after seven days. Do not answer
“No” to the personal-use question unless the product genuinely begins serving
external users. A new interactive authorization may show the unverified-app
warning; the owner can continue through it under Google's personal-use path.

## Current console state

- Branding contains the app name, support email, homepage, privacy policy,
  terms, authorized domain and developer contact. The exact
  `https://roy-elia.github.io/alcaraz-attack-policies/` URL-prefix is verified in
  Search Console through the deployed HTML meta tag. Keep that tag deployed.
- Data Access lists exactly the three default scopes below. The optional
  playlist scope is absent because playlist filing remains disabled. The saved
  justification describes one owner-controlled channel, digest-bound human
  approval, bounded analytics collection, 30-day raw-data retention, and the
  fail-closed derived-metric gate.
- The continuous demo was recorded, redacted, uploaded, and attached to Data
  Access. Its YouTube copy was made Private after Google rejected the personal-
  use submission; the reviewed source remains local for a future eligible use.
- Verification Center may still describe the scopes as requiring verification.
  Local operations suppress that action only through the separate personal-use
  attestation and continue to report the scopes as unverified.

Google's personal-use exception and audience behavior are documented at
https://support.google.com/cloud/answer/13464323 and
https://support.google.com/cloud/answer/15549945.

## Exact scopes

Keep exactly the defaults in `services/youtube_oauth.py` and Google Data Access:

| Scope | Why the pipeline needs it | Evidence to show |
| --- | --- | --- |
| `https://www.googleapis.com/auth/youtube.upload` | Upload the exact human-approved MP4 to the operator's channel. | Telegram approval, content digest, resumable upload, processing poll. |
| `https://www.googleapis.com/auth/youtube.readonly` | Confirm the authenticated channel before upload and read public statistics for pipeline-owned posts. | Expected-channel mismatch refusal and bounded `channels.list`/`videos.list` requests. |
| `https://www.googleapis.com/auth/yt-analytics.readonly` | Read 24-hour and 72-hour retention and subscriber metrics for pipeline-owned posts. | Performance worker query and local aggregate report. |
| `https://www.googleapis.com/auth/youtube.force-ssl` (optional) | Insert a successfully published Short into one configured channel playlist. It is requested only when `YOUTUBE_PLAYLIST_FILING_ENABLED=true`. | Opt-in configuration, playlist classification, configured playlist IDs, and the post-upload insert request. |

The broad `youtube` scope is no longer requested. Keep playlist filing disabled
unless its value justifies the additional `youtube.force-ssl` permission.

## If the product stops being personal use

Do not resubmit merely to remove the warning. First establish a real external
user model, update the product and public documentation to match it, and set
`YOUTUBE_OAUTH_PERSONAL_USE_ONLY=false`. Then use this retained checklist:

1. Verify ownership of the production domain used by the OAuth homepage,
   privacy-policy URL, and terms URL. All three must be public and linked from
   the homepage.
2. In Google Auth Platform, keep the app name, support email, developer contact,
   authorized domain, and exact scopes aligned with the deployed pages and this
   repository.
3. Provide a concise justification for each scope from the table above. State
   that the app operates one owner-controlled channel and does not sell, share,
   or advertise from Google user data.
4. Record one continuous demo: sign in, select the account, show the channel
   identity check, review the exact video in Telegram, approve it, upload it,
   show provider completion, then show the bounded performance report. If the
   optional playlist scope is included, also show playlist filing. Redact client
   secrets and tokens, but leave scope names, channel identity, and the
   approval-to-upload sequence visible.
5. Submit for verification. Set
   `YOUTUBE_OAUTH_SCOPE_VERIFICATION_COMPLETE=true` only after Google reports
   approval for the exact active scopes.
6. Run `authorize_youtube.py` only when a replacement token is actually needed.
   Then run `youtube_oauth_health_worker.py` and `operations.py status`.

## Future external-use evidence manifest

Attach or retain these items with the submission:

- OAuth client type and authorized loopback redirect URI.
- Commit hash used in the demo.
- Redacted authorization URL showing the exact scopes and PKCE parameters.
- Test output for `tests/test_youtube_oauth.py`, `tests/test_oauth_tokens.py`,
  `tests/test_publisher_local_upload.py`, and `tests/test_youtube_performance.py`.
- Public homepage, privacy-policy, and terms links.
- A redacted audit event sequence showing the render digest, explicit approval,
  channel recheck, upload, playlist filing, and terminal publication ID.
- A separate YouTube Data API compliance-audit submission for the Analytics and
  Reporting Additional Policy. Keep
  `YOUTUBE_DERIVED_METRICS_COMPLIANCE_ACCEPTED=false` until written acceptance;
  the product suppresses every derived metric while it is false.

Google's current verification overview and sensitive-scope requirements are:

- https://support.google.com/cloud/answer/13464321
- https://support.google.com/cloud/answer/13461325
- https://support.google.com/cloud/answer/7454865
