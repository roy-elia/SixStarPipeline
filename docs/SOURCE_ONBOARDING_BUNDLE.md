---
owner: roy-elia
status: active
last_updated: 2026-11-23
source_of_truth: local
tags: []
---
# Source onboarding bundle

Do not activate a new creator account from a handle alone. Keep one private JSON
bundle per creator containing the exact account and route, documented rights,
and checksums for representative fixtures. Validate it before touching the
rights ledger or source registry:

```bash
.venv/bin/python validate_source_bundle.py /private/path/source-bundle.json
```

Required JSON fields are `source_account`, `source_platform`,
`destination_platforms`, `licensor`, `evidence_reference`, `valid_from`,
`valid_until`, `territories`, `derivative_edits_allowed`,
`watermark_removal_allowed`, `commercial_use_allowed`, `audio_cleared`,
`graphics_cleared`, `attribution_required`, `attribution_text`, and `fixtures`.
Each fixture contains a relative `path`, lowercase SHA-256, and `canary_role`.

Validation is read-only. A passing result supplies the normalized grant and the
remaining activation sequence. The operator still adds the grant, allowlists and
registers the account, installs any rights-gated watermark fixture, and completes
a private end-to-end canary. Do not store rights evidence or creator media in Git.

Use [`SOURCE_PERMISSION_REQUEST.md`](SOURCE_PERMISSION_REQUEST.md) before
building the bundle. A creator's reply is sufficient only when it identifies
the exact account and grants every right needed by the intended route. A general
“you can repost” message does not establish rights to third-party match footage,
music, graphics, derivative editing, or watermark removal.

The source registry may keep prospects disabled while permission is pending. Do
not turn a prospect into an enabled source, create a rights-ledger grant, or
install its fixtures until the evidence is complete and this validator passes.
This preserves the pipeline's fail-closed behavior while authorization work
happens outside the repository.
