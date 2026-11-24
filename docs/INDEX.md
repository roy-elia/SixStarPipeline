---
owner: roy-elia
status: active
last_updated: 2026-11-24
source_of_truth: local
tags: [index]
---
# docs index

Purpose: shared, durable context for SixStarPipeline. Read this before placing or finding a file.

Most of these files were copied from the AlcarazAttackPipeline repository on 2026-11-23 and still describe that project. Summaries below say what each file covers, not that it is current for Six Star (see the owner questions in `AGENTS.md`).

| File | Summary (one line) | Read when | Owner |
|---|---|---|---|
| `docs/PIPELINE_REFERENCE.md` | Complete system reference: what it is, how it works, what is broken, what is next. | New to the project | roy-elia |
| `docs/FIELD_NOTES.md` | Measured findings and wrong first conclusions that are expensive to re-derive. | Before investigating anything | roy-elia |
| `docs/NEXT_STEPS.md` | Short operational queue of open work (parts stale). | Choosing what to do next | roy-elia |
| `docs/CODEX_MIGRATION.md` | Host paths, Python versions, and what the old Claude harness provided. | New machine or new tool | roy-elia |
| `docs/SESSION_HANDOFF_2026-08-24.md` | Dated handoff from a remote session (live configuration, commands). | Tracing history of a 2026-08 decision | roy-elia |
| `docs/GROWTH_OPTIMIZATION_PLAN.md` | Plan for supply, retention and metadata quality within platform eligibility limits. | Planning growth work | roy-elia |
| `docs/NEXT_LEVEL_CONTROLS.md` | Planning and recovery controls (runway, yield) that do not widen publish authority. | Changing `operations.py status` or planning | roy-elia |
| `docs/CREATOR_ORIGINAL_PILOT.md` | Five-video pilot for creator-supplied footage. | Working on the original-content route | roy-elia |
| `docs/ORIGINAL_ANALYSIS_FORMAT.md` | Proposed 60-90 second original analysis format as a separate route. | Working on the original-content route | roy-elia |
| `docs/RIGHTS_OUTREACH.md` | Licensing correspondence tracker; never grants publication permission. | Contacting a source creator | roy-elia |
| `docs/SOURCE_PERMISSION_REQUEST.md` | Permission request text for source creators. | Drafting a rights request | roy-elia |
| `docs/SOURCE_ONBOARDING_BUNDLE.md` | Per-creator private bundle and its validation before activation. | Onboarding a source account | roy-elia |
| `docs/SOURCE_SCOUT.md` | `scout_measure.py`: report-only measurement of public profiles. | Ranking source candidates | roy-elia |
| `docs/PRIVATE_BACKUPS.md` | Encrypted snapshot of runtime state with `backup_private_state.py`. | Backing up or restoring state | roy-elia |
| `docs/WARM_RECOVERY.md` | Off-machine recovery kit and quarterly test. | Disaster recovery | roy-elia |
| `docs/VM_SERVICE_USER_PLAN.md` | Plan (not implemented) to run the VM service as a dedicated user. | Hardening the VM | roy-elia |
| `docs/YOUTUBE_COMPLIANCE_AUDIT.md` | YouTube Analytics and Reporting compliance audit. | Touching YouTube data handling | roy-elia |
| `docs/google-oauth-verification.md` | Google OAuth scope verification steps. | OAuth verification or blockers | roy-elia |
| `docs/PRIVACY_POLICY.md` | Public privacy policy text. | Changing data handling | roy-elia |
| `docs/TERMS_OF_SERVICE.md` | Public terms of service text. | Changing public terms | roy-elia |
| `docs/tiktok-audit/APP_REVIEW_PAYLOAD.md` | TikTok Direct Post app review payload. | TikTok app review | roy-elia |
| `docs/superpowers/specs/` | Design specs, one per feature, dated 2026-08 (6 files). | Understanding why a feature is built as it is | roy-elia |
| `docs/superpowers/plans/` | Implementation plans, dated 2026-08 (4 files). | Tracing how a feature was built | roy-elia |

## Where does X go
| I am producing | Put it in | Owning skill | Tracked |
|---|---|---|---|
| Python module or CLI | repository root (existing convention) | manual | Yes |
| Python test | `tests/test_<topic>.py` | manual | Yes |
| Remotion or Node code | `watermark/` | `remotion-best-practices` | Yes |
| Deployment unit or script | `deploy/<target>/` | manual | Yes |
| Helper script for agents | `bin/` | manual | Yes |
| Project documentation | `docs/<NAME>.md` with front matter | manual | Yes |
| Design spec or implementation plan | `docs/superpowers/specs/` or `docs/superpowers/plans/` (`YYYY-MM-DD-<topic>.md`) | manual | Yes |
| A decision and its reasoning | `docs/decisions/YYYY-MM-DD-<topic>.md` (created on first use) | manual | Yes |
| Session handoff | `state/sixstar-pipeline/HANDOFF.md` (created on first use; the copied `state/alcaraz-attack-pipeline/` also exists) | `handoff` | Yes |
| Runtime ledgers, audit logs, credentials, backups | `runs/`, `.env` | n/a | No (ignored) |
| Exploratory draft | `output/` | any | No |
| Scratch or pulled copy of an external page | `temp/` | any | No |

## Sources of truth
| Content | System of record | Role of this repo | Link recorded in |
|---|---|---|---|
| Code, docs, decisions | This repository | Owner record | none |
| Tickets and bugs | GitHub Issues on roy-elia/SixStarPipeline | Link only | Pull request description |
| Production runtime data (ledgers, audit store) | `runs/` in the live checkout | Not tracked | `AGENTS.md` section 3 |
| Credentials and OAuth tokens | `.env` and local key stores | Not tracked | `docs/PRIVATE_BACKUPS.md` |
| Long-form docs, designs, research | No external system recorded | Owner record | Owner question in `AGENTS.md` |

## Rules for this folder
- Every Markdown file here starts with front matter (`templates/front-matter.md` in ai-standards).
- Summaries come before raw sources; raw files go in a `sources/` folder beside their summary.
