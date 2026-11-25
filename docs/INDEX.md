---
owner: roy-elia
status: active
last_updated: 2026-11-24
source_of_truth: local
tags: [index]
---
# docs index

Purpose: shared, durable context for SixStarPipeline. Read this before placing or finding a file.

All of these files were copied from the AlcarazAttackPipeline repository on 2026-11-23. Summaries below say what each file covers, not that it is current for Six Star.

**needs-review** in the Status column (and `status: needs-review` in the file's front matter) means the file still describes the Alcaraz tennis project. Do not trust its project names, paths, accounts, URLs or claims for Six Star until the owner reviews it. Open questions: `docs/owner-questions.md`.

| File | Summary (one line) | Read when | Status | Owner |
|---|---|---|---|---|
| `docs/pipeline-reference.md` | Complete system reference: what it is, how it works, what is broken, what is next. | New to the project | **needs-review** | roy-elia |
| `docs/field-notes.md` | Measured findings and wrong first conclusions that are expensive to re-derive. | Before investigating anything | **needs-review** | roy-elia |
| `docs/next-steps.md` | Short operational queue of open work (parts stale). | Choosing what to do next | **needs-review** | roy-elia |
| `docs/owner-questions.md` | Open questions for the owner, moved from `AGENTS.md`. | Before trusting a doc, path, account or name that still says Alcaraz | active | roy-elia |
| `docs/working-rules-reference.md` | Background, traps and command table behind the `AGENTS.md` rules (moved from it). | A rule in `AGENTS.md` points there, or you need a command | active | roy-elia |
| `docs/go-live.md` | Staged mock-to-live canary ladder (moved from the root `GO_LIVE.md`). | Enabling any live side effect | **needs-review** | roy-elia |
| `docs/codex-migration.md` | Host paths, Python versions, and what the old Claude harness provided. | New machine or new tool | **needs-review** | roy-elia |
| `docs/archive/2026-08-24-session-handoff.md` | Dated handoff from a remote session (live configuration, commands). | Tracing history of a 2026-08 decision | **needs-review** | roy-elia |
| `docs/growth-optimization-plan.md` | Plan for supply, retention and metadata quality within platform eligibility limits. | Planning growth work | **needs-review** | roy-elia |
| `docs/next-level-controls.md` | Planning and recovery controls (runway, yield) that do not widen publish authority. | Changing `operations.py status` or planning | active | roy-elia |
| `docs/creator-original-pilot.md` | Five-video pilot for creator-supplied footage. | Working on the original-content route | active | roy-elia |
| `docs/original-analysis-format.md` | Proposed 60-90 second original analysis format as a separate route. | Working on the original-content route | **needs-review** | roy-elia |
| `docs/rights-outreach.md` | Licensing correspondence tracker; never grants publication permission. | Contacting a source creator | active | roy-elia |
| `docs/source-permission-request.md` | Permission request text for source creators. | Drafting a rights request | active | roy-elia |
| `docs/source-onboarding-bundle.md` | Per-creator private bundle and its validation before activation. | Onboarding a source account | active | roy-elia |
| `docs/source-scout.md` | `scout_measure.py`: report-only measurement of public profiles. | Ranking source candidates | **needs-review** | roy-elia |
| `docs/private-backups.md` | Encrypted snapshot of runtime state with `backup_private_state.py`. | Backing up or restoring state | **needs-review** | roy-elia |
| `docs/warm-recovery.md` | Off-machine recovery kit and quarterly test. | Disaster recovery | **needs-review** | roy-elia |
| `docs/vm-service-user-plan.md` | Plan (not implemented) to run the VM service as a dedicated user. | Hardening the VM | **needs-review** | roy-elia |
| `docs/youtube-compliance-audit.md` | YouTube Analytics and Reporting compliance audit. | Touching YouTube data handling | **needs-review** | roy-elia |
| `docs/google-oauth-verification.md` | Google OAuth scope verification steps. | OAuth verification or blockers | **needs-review** | roy-elia |
| `docs/privacy-policy.md` | Public privacy policy text. | Changing data handling | **needs-review** | roy-elia |
| `docs/terms-of-service.md` | Public terms of service text. | Changing public terms | **needs-review** | roy-elia |
| `docs/tiktok-audit/app-review-payload.md` | TikTok Direct Post app review payload. | TikTok app review | **needs-review** | roy-elia |
| `docs/specs/INDEX.md` | Index of design specs, one per feature, dated 2026-08 (6 files). | Understanding why a feature is built as it is | 3 of 6 **needs-review** | roy-elia |
| `docs/plans/INDEX.md` | Index of implementation plans, dated 2026-08 (4 files). | Tracing how a feature was built | 4 of 4 **needs-review** | roy-elia |

## Whole-repository document index

Moved verbatim from `AGENTS.md` on 2026-11-24. Paths in this table and the next
are from the repository root.

| Need | File | Read when |
|---|---|---|
| Where files go, sources of truth, every doc | `docs/INDEX.md` | Placing or finding any file |
| System overview, what is broken, what is next | `docs/pipeline-reference.md` | New to the project |
| Measured findings | `docs/field-notes.md` | Before investigating anything |
| Open work | `docs/next-steps.md` | Choosing what to do next |
| Staged mock-to-live ladder | `docs/go-live.md` | Enabling any live side effect |
| Host paths, Python versions, Codex setup | `docs/codex-migration.md` | New machine or new tool |
| Helper commands | `bin/README.md` | Using `bin/q` or the job wrappers |

## Task-to-context routing

| Request type | Read first | Load if needed |
|---|---|---|
| Orient on the system | `docs/pipeline-reference.md` | `README.md` |
| Investigate a bug or measurement | `docs/field-notes.md` | `docs/pipeline-reference.md` |
| Go live or change a live toggle | `docs/go-live.md` | `docs/warm-recovery.md` |
| Source rights and permissions | `docs/rights-outreach.md` | `docs/source-permission-request.md`, `docs/source-onboarding-bundle.md` |
| Watermark or Remotion work | `watermark/README.md` | `docs/field-notes.md` |
| Deploy to the Oracle VM | `deploy/oracle-free/README.md` | `docs/vm-service-user-plan.md`, `docs/private-backups.md` |
| Platform compliance | `docs/youtube-compliance-audit.md` | `docs/google-oauth-verification.md` |
| Change structure or add a folder | `docs/INDEX.md` | the standard (`AGENTS.md`, "Document index") |

## Where does X go
| I am producing | Put it in | Owning skill | Tracked |
|---|---|---|---|
| Python module or CLI | repository root (existing convention) | manual | Yes |
| Python test | `tests/test_<topic>.py` | manual | Yes |
| Remotion or Node code | `watermark/` | `remotion-best-practices` | Yes |
| Deployment unit or script | `deploy/<target>/` | manual | Yes |
| Helper script for agents | `bin/` | manual | Yes |
| Project documentation | `docs/<topic>.md` (lowercase-hyphen name) with front matter | manual | Yes |
| Design spec or implementation plan | `docs/specs/` or `docs/plans/` (`YYYY-MM-DD-<topic>.md`) | manual | Yes |
| A decision and its reasoning | `docs/decisions/YYYY-MM-DD-<topic>.md` (created on first use) | manual | Yes |
| Session handoff | `state/sixstar-pipeline/HANDOFF.md` (copied from the Alcaraz project on 2026-11-23; still describes it) | `handoff` | Yes |
| Runtime ledgers, audit logs, credentials, backups | `runs/`, `.env` | n/a | No (ignored) |
| Exploratory draft | `output/` | any | No |
| Scratch or pulled copy of an external page | `temp/` | any | No |

## Sources of truth
| Content | System of record | Role of this repo | Link recorded in |
|---|---|---|---|
| Code, docs, decisions | This repository | Owner record | none |
| Tickets and bugs | GitHub Issues on roy-elia/SixStarPipeline | Link only | Pull request description |
| Production runtime data (ledgers, audit store) | `runs/` in the live checkout | Not tracked | `AGENTS.md` section 3 |
| Credentials and OAuth tokens | `.env` and local key stores | Not tracked | `docs/private-backups.md` |
| Long-form docs, designs, research | No external system recorded | Owner record | `docs/owner-questions.md` |

## People and owners

Moved verbatim from `AGENTS.md` on 2026-11-24.

| Person | Handle | Owns |
|---|---|---|
| roy-elia | @roy-elia | Everything (solo repository; also the CODEOWNERS entry) |

## Rules for this folder
- Every Markdown file here starts with front matter (`templates/front-matter.md` in ai-standards).
- Summaries come before raw sources; raw files go in a `sources/` folder beside their summary.
