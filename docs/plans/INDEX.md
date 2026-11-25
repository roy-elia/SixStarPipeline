---
owner: roy-elia
status: active
last_updated: 2026-11-24
source_of_truth: local
tags: [index]
---
# docs/plans index

Purpose: step-by-step implementation plans, each written from a spec in
`docs/specs/`. All were copied from AlcarazAttackPipeline on 2026-11-23 (they
were under `docs/superpowers/plans/` there) and still describe the Alcaraz
tennis project, so all are **needs-review**; see `docs/INDEX.md`. They are
dated records: read `claude/review-fixes` in them as `main`
(`docs/working-rules-reference.md` section 2).

| File | What it holds | Read when | Status |
|---|---|---|---|
| `2026-08-13-reject-reason-revision-loop-phase-1.md` | Reject-with-reason revision loop, phase 1. | Tracing how rejection reasons were built | **needs-review** |
| `2026-08-18-madeby-sweep.md` | Sign-off bar-sweep implementation. | Tracing how the sign-off was built | **needs-review** |
| `2026-08-18-source-mark-cover-ladder.md` | Source mark cover ladder (remove, then cover, then crop). | Tracing the source-watermark ladder | **needs-review** |
| `2026-08-18-weekly-digest-deep-analysis.md` | Weekly digest deep analysis. | Tracing how the weekly digest was built | **needs-review** |

## Local rules
- Name: `YYYY-MM-DD-<topic>.md`, lowercase-hyphen; link the spec it implements.
- Front matter on every file (`owner`, `status`, `last_updated`, `source_of_truth`).

Owner: roy-elia.
