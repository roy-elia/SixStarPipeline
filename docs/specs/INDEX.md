---
owner: roy-elia
status: active
last_updated: 2026-11-24
source_of_truth: local
tags: [index]
---
# docs/specs index

Purpose: design specs written before a feature was built, one per feature.
All were copied from AlcarazAttackPipeline on 2026-11-23 (they were under
`docs/superpowers/specs/` there). **needs-review** means the spec still
describes the Alcaraz tennis project; see `docs/INDEX.md`.

| File | What it holds | Read when | Status |
|---|---|---|---|
| `2026-08-12-telegram-notifications-commands-design.md` | Telegram notification formatting, weekly report, and reply commands. | Changing Telegram messages or commands | active |
| `2026-08-13-reject-reason-revision-loop-design.md` | Reject-with-reason revision loop (implemented, both phases). | Changing rejection handling or revisions | **needs-review** |
| `2026-08-16-external-uptime-ping-design.md` | External uptime ping. | Changing uptime or outage reporting | active |
| `2026-08-18-madeby-sweep-design.md` | Sign-off tag: bar-sweep rebuild of `AlcarazMadeBy`. | Changing the sign-off animation | **needs-review** |
| `2026-08-18-watermark-scan-cache-design.md` | Caching the source watermark scan. | Changing the watermark scan or its cache | active |
| `2026-08-18-weekly-digest-deep-analysis-design.md` | Weekly digest: deep analysis and a readable report. | Changing the weekly digest | **needs-review** |

## Local rules
- Name: `YYYY-MM-DD-<topic>-design.md`, lowercase-hyphen.
- The matching implementation plan goes in `docs/plans/`.
- Front matter on every file (`owner`, `status`, `last_updated`, `source_of_truth`).

Owner: roy-elia.
