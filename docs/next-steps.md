---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Next steps

Current as of 2026-09-11. This file is the short operational queue. Keep measured
history and expensive investigations in `field-notes.md`; keep the architecture
map in `pipeline-reference.md`.

## External operator state

### Google OAuth personal-use path — completed 2026-09-12

The `alcarazattackpipeline` Google Auth audience now reports `In production`.
Its Branding page uses the existing public policy site at
`https://roy-elia.github.io/alcaraz-attack-policies/`, and the production
attestation is enabled in the deployed environment.

The token stopped refreshing after its access token expired on 2026-09-07 and
the provider returned `invalid_grant`. A replacement authorization restored the
route on 2026-09-11; the health worker now reports `ready`.

Google refused the 2026-09-12 verification submission because the truthful
questionnaire answer is “Personal use only.” That is the product: one local
operator and one owner-controlled channel. Do not answer otherwise merely to
enter review. Keep the audience in Production so authorization does not return
to Testing's seven-day expiry, leave
`YOUTUBE_OAUTH_SCOPE_VERIFICATION_COMPLETE=false`, and set
`YOUTUBE_OAUTH_PERSONAL_USE_ONLY=true`. A new interactive authorization may
show the warning; the owner can continue through it. Revisit verification only
if the product genuinely starts serving external users. The decision and future
evidence path are in `docs/google-oauth-verification.md`.

### TikTok publication path — operator action remains

Direct Post is not an eligible path for this graph: every TikTok destination is
cross-platform repurposing, one of the product patterns TikTok's current Content
Sharing Guidelines exclude. Preflight now refuses Direct Post regardless of
`TIKTOK_CLIENT_AUDITED`; account audit state cannot change the product use case.
A public creator-facing, creator-original workflow would be a separate product
with its own review UI and audit submission. The requirements remain documented
in `docs/tiktok-audit/app-review-payload.md`.

The current deployment has the already-built inbox/draft route enabled. It is
the viable unaudited path: it requires `video.upload`, leaves final publication
to the operator through TikTok's Inbox notification, and records the pipeline
result as `drafted`, not `success`. Check the Inbox for each approved upload;
Profile -> Drafts remains empty for this API flow.

The handoff worker now sends a bounded action reminder after 15 minutes and no
more than hourly after that. Operations separately reports the one-hour SLA.
After seven days without a provider or operator result, it records `EXPIRED`,
keeps the source blocked from reuse, and still permits a later explicit operator
correction. This reduces missed handoffs but does not perform the creator-only
final step.

## LaunchAgent topology

Local TikTok discovery supports named profiles. It does not support search, and
the paid search fallback is disabled by the zero-dollar scraper budget. Never
install an unattended TikTok route with `--discovery-mode search` under the
current deployment.

The supported production topology is one named-profile TikTok-to-YouTube
supervisor, which also owns the shared sidecars:

```bash
.venv/bin/python manage_launch_agent.py \
  --label com.alcarazattack.pipeline.tiktok-to-youtube \
  install --route tiktok_to_youtube --discovery-mode profiles \
  --accounts example_creator_a example_creator_c --backup-accounts example_creator_e \
  --interval 900 --jitter 60
```

`manage_launch_agent.py` rejects either production label when paired with the
wrong route, defaults to profile discovery, and never invents account names.
The old `youtube-to-tiktok` label must remain unloaded unless a separate eligible
creator-original product replaces that route.

### Current deployment state — hardening live, cleanup disabled

The 2026-09-13 source-supply pass found that six recently analyzed,
rights-cleared clips were 20.4–29.5 seconds and were rejected solely by the
30-second output floor before the semantic gate could decide them. The opt-in
short-edit rescue now accepts complete native clips down to 20 seconds while
keeping 30–45 seconds preferred and every existing quality and approval gate.
It is deployed with `SOURCE_SHORT_EDIT_RESCUE_ENABLED=true`. An isolated replay
accepted the exact formerly blocked 29.546-second source at 84.2/100 and planned
one native-speed clip without padding or replay. Watch the first actual rescued
render in Telegram and leave the 20-second floor unchanged until real retention
evidence exists.

The 2026-09-11 strict staging gate rejected both available `example_creator_c` marked
fixtures. The first repair changed moving-subject pixels in 147 frames, left
contrast residue in 152 frames, and added seams in 33 frames. The second changed
moving-subject pixels in 225 frames, left contrast residue in 112 frames, and
added seams in 31 frames. Neither fixture is acceptable as a full-path repair
control.

The verified watermark-hardening change is now merged and loaded, but
`SOURCE_WATERMARK_CLEANUP_ACCOUNTS` remains empty. Its dormant quality policy is
`strict`, and the deployment canary is deliberately disabled only while cleanup
is disabled. The live TikTok-to-YouTube registry has one enabled source,
`example_creator_a`; `example_creator_c`, uncanaried sources, and placeholder-evidence sources
remain disabled. Fourteen immutable watermark-removal supplements record the
operator-confirmed `REV-2026-9948X` authority without changing the original
grants; `FILL IN` grants remain unauthorized.

Do not re-enable cleanup or its canary until a licensed 30–45 second marked
fixture passes the strict full repair/render/rescan gate and the same account
also has a clean negative control. Re-enable one account at a time and retain
human review for the first repaired outputs.

The read-only `tools/watermark_qualify.py --accounts <handles>` reports each
licensed account's stage on that path (rights, mark audit, fixtures, strict
canary) and the single next step; the `watermark-qualifier` subagent
(`.claude/agents/watermark-qualifier.md`) drives it from an isolated worktree.
Neither enables cleanup or changes `.env`.

## Failure triage

Run these before reading raw logs:

```bash
.venv/bin/python manage_launch_agent.py status
.venv/bin/python diagnose.py
.venv/bin/python operations.py status
```

Failed cycles write a sanitized terminal diagnosis to
`runs/last_discovery_reasons.json`, including route, thread, stage, category,
summary, and exit code. The scheduler accepts it only when the thread and exit
code match the child it launched. Telegram therefore distinguishes preflight,
discovery, render, and watermark-removal failures even though process exit 21
remains the generic pipeline error.

The operations snapshot counts production render outcomes over the last seven
days, excludes the `local` test thread, and separates source access, source
processing, watermark removal, render, and output-validation failures. Use the
latest category to choose between `diagnose.py`, the per-thread audit, and
`diagnose_watermark.py`.

## Engineering status

The 2026-09-05 remediation closed the code-owned backlog:

1. Completed watermark scans are cached by source bytes, account, both scan
   windows, detector version, detector parameters and implementation bytes, and
   exact template bytes. Cache lookup happens before the shared render lock, is
   checked again after locking, and timeouts are never cached.
2. Render failures carry a stable failure class. Source-access failures skip a
   pointless same-source render retry and can return once to strategy for the
   next already-qualified source; compute failures retain the bounded retry.
3. Persistent low-contrast marks have a separate temporal-minimum template type
   (`.wmpersist.pgm`). Capture it only from verified source footage with
   `manage_watermark_templates.py capture --persistent`; no template means no
   scan and no edit.
4. YouTube courtesy credit is derived from the selected source account.
   Rights-grant attribution remains a separate, approval-bound licence line.
5. Source view floors can be configured per route, with the global floor as a
   fallback. The example deployment uses 15,000 for TikTok sources and 0 for the
   smaller YouTube source pool.
6. macOS Vision is the explicit production OCR engine. Representative creator
   caption and broadcast-text fixtures guard a deterministic caption rule, and
   positive OCR evidence cannot be cleared by the model's broadcast-graphics
   confirmation.
7. Non-terminal audit runs older than the grace period are reconciled to failed
   at startup unless a live scheduler or approval process owns their thread id.
8. The operations snapshot reports the subscribe-cue before/after cohort and
   stays `collecting` until ten settled post-change 72-hour observations exist.
9. The clean-plate backend decodes only the repair window plus donor margins and
   reconstructs independent target frames across four bounded workers. The old
   path computed the decode bounds but still dumped the entire source to PNG;
   a 5.75-second live repair produced 2.2 GB before this correction. The exact
   production replay now repairs all 301 target frames in about 210 seconds,
   retains 14 donors with minimum depth 10, and guesses 0.0% of repaired pixels.
10. Local Ollama text requests have a 300-second transport deadline. A server
    that stops producing without closing the response now fails inside the
    scheduler's hard cycle ceiling instead of consuming the rest of that window.
11. Source-rejection entries include the complete watermark repair-policy
    fingerprint. Changes to renderer/inpainting/verifier code, templates, backend,
    clean-plate thresholds, worker count, or timeout automatically reopen a stale
    `watermark_repair_unavailable` retirement.
12. The private watermark canary is a versioned multi-fixture inventory. One
    `full` fixture exercises cold detection, clean-plate repair, Remotion, final
    media validation, and output rescan; short `detection` and `negative`
    controls cover additional templates and false positives. Install/restart
    runs the whole inventory before bootout.
13. Canary results and render audit events carry the exact repair-policy
    fingerprint. Operations reports pre-canary failures as historical, starts a
    fresh active failure epoch only after a matching canary pass, and marks an
    old pass stale after any relevant code, template, backend, or threshold
    change.
14. TikTok Direct Post now includes the `is_aigc` declaration in its
    approval-bound request shape, but pipeline preflight rejects Direct Post for
    this cross-platform product. The live Inbox handoff remains the supported
    route.
15. Every production render records source risk, wall time, attempts, and a
    terminal outcome in a 30-day private ledger. Operations reports the 85%
    success and 12-minute p95 targets; source ranking uses only a capped account
    adjustment after three real attempts.
16. The Telegram review card exposes direct **Revise metadata** and conditional
    **Use backup** actions while a revision remains. Operations includes pending
    reviews, queue readiness, TikTok handoffs, and OAuth scope work in one action
    center.
17. The analysis-edit experiment is implemented but remains off. It assigns a
    stable YouTube-only control/treatment, renders one grounded mid-edit callout,
    joins the result to settled 72-hour owned-post metrics, and withholds a
    winner until both cohorts meet the configured sample floor and retention
    guardrail.
18. `manage_launch_agent.py verify` now exercises runtime files, the exact route
    preflight, watermark inventory, isolated queue transitions, unknown `.env`
    keys, and a non-secret effective configuration manifest without changing
    launchd. Install runs the same additional queue gate.
19. Supervisor health separates the launchd process from route readiness. The
    operations snapshot reports consecutive hard-gate failures, last productive
    cycle, last confirmed YouTube publish, and the blocker preventing queue
    replenishment. The existing uptime monitor receives `/start`, success, and
    `/fail` signals instead of treating a live failure loop as healthy.
20. OAuth endpoint failures retain only an allowlisted reason code. Persistent
    operator failures are cached for one hour against the token revision; a new
    token invalidates the latch immediately.
21. Telegram polling records last success and its current failure streak, with
    bounded jittered backoff reaching five minutes during a long outage.
    `/actions` lists actionable cards and gives TikTok Inbox rows explicit
    Published/Failed reconciliation controls.
22. Optimizer audit rows distinguish malformed, ungrounded, regeneration, and
    platform-rule fallback. One constrained regeneration is permitted before a
    source-derived fallback, and deterministic platform validation runs after
    either path.
23. Backup creation and verification leave a private freshness receipt.
    Operations reports archive age and warns while the default key remains next
    to the ciphertext.
24. Watermark hardening now includes opt-in local-contrast and multi-phase
    templates, same-shot donor enforcement, strict per-frame residual blocking,
    seam/flicker gates, digest-bound Telegram QA contact sheets, duration-aware
    first-pass Remotion bitrate control, and an account/policy circuit breaker.
    Repeated mechanical or reviewer-visible failures quarantine only the affected
    cleanup policy and surface in operations status.

25. Rights checks fail closed when a legacy active grant still contains the
    literal `FILL IN` licensor or evidence sentinel. `manage_rights.py audit`
    reports those rows alongside unsanctioned timezone-naive writes, and source
    re-enablement rechecks current rights instead of trusting old registration.
26. TikTok Inbox handoffs expire after seven unresolved days into a distinct
    `EXPIRED` status. Expiry closes reminder noise without claiming publication,
    preserves deduplication, and remains correctable through the existing
    Published/Failed operator actions.
27. The private-backup key defaults outside the project tree under macOS
    Application Support. Archive verification and isolated extraction remain
    required; an off-device or password-manager key copy is still an operator
    responsibility.

Preview stale Telegram review reconciliation before changing any card:

```bash
.venv/bin/python reconcile_reviews.py --runs-dir runs
```

After checking the exact render references, apply the projection and remove the
obsolete Telegram keyboards with `--apply --clear-keyboards`.

Do not retune the animated watermark IoU margins until a new real-media negative
set is assembled and checked for source duplication. The detector tests use
synthetic clean and marked fixtures, but copyrighted calibration clips remain
private operator material and are intentionally not committed.

## Verification

Before merging a change:

```bash
ruff check .
.venv/bin/python -m pytest -q
npm run --prefix watermark lint
npm test --prefix watermark
.venv/bin/python simulate_pipeline.py --local-llm
```

Do not run the full suite while `renderEdit.mjs` is active. Always run route
preflight with the exact accounts and destination configuration before installing
or restarting a production supervisor. Keep the private inventory current with
`watermark_canary.py inventory` and `install`; deployment runs it automatically
once `SOURCE_WATERMARK_CANARY_ENABLED=true`.

Run the combined non-mutating deployment check before install:

```bash
.venv/bin/python manage_launch_agent.py \
  --label com.alcarazattack.pipeline.tiktok-to-youtube \
  verify --route tiktok_to_youtube --discovery-mode profiles \
  --accounts example_creator_a example_creator_c --backup-accounts example_creator_e
```

## Sources of truth

- `AGENTS.md`: repository operating rules.
- `codex-migration.md`: Codex/worktree/deployment workflow.
- `field-notes.md`: measured production evidence and resolved investigations.
- `pipeline-reference.md`: architecture and the dated 2026-09-05 review snapshot.
- `docs/tiktok-audit/app-review-payload.md`: TikTok product/audit constraints.
