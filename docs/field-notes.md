---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Field notes

Measurements and findings that are expensive to re-derive, and wrong conclusions
that were reached first. Check here before investigating anything in these areas.

These lived in an assistant-specific memory store outside the repository until
2026-09-05, which meant they were invisible to the repo, to CI, and to any other
tool. They are in Git now. **Keep them here.** When you measure something that
cost more than an hour, or when you eliminate a plausible hypothesis, add it.

Each entry says what was measured, when, and what to do about it. Dates matter:
several of these describe a pipeline that has since changed, and they say so.

---

## Contents

- [Host and environment](#host-and-environment)
- [Reading the instruments](#reading-the-instruments)
- [Renders](#renders)
- [Watermarks: detection](#watermarks-detection)
- [Watermarks: removal](#watermarks-removal)
- [The sign-off asset](#the-sign-off-asset)
- [Discovery and sources](#discovery-and-sources)
- [Review, feedback and Telegram](#review-feedback-and-telegram)
- [Publishing](#publishing)
- [Channel performance](#channel-performance)
- [External blockers](#external-blockers)

---

## Host and environment

### The whole system runs on one laptop

M1 MacBook Pro, 16 GB, as two user LaunchAgents
(`com.alcarazattack.pipeline.youtube-to-tiktok` and `...tiktok-to-youtube`), both
`supervisor.py --interval 900 --jitter 60`. Ollama, Remotion, yt-dlp and all
state are local, so **nothing runs when the laptop is off**.

Checked 2026-08-16:

- Battery at 1,164 cycles, 74 % maximum capacity, condition **Service
  Recommended**. Permanent AC operation is the plan, which makes replacement the
  sensible move first — heat plus high charge on a worn cell is the swelling case.
- FileVault is **on**, so auto-login is impossible and any reboot stops
  everything at the unlock screen until someone is physically there.
- `AutomaticallyInstallMacOSUpdates` was `1`. Self-installing updates that reboot
  overnight are the most likely cause of a silent multi-day outage.
- `displaysleep` was `0`. Idle and disk sleep are already handled in code:
  `supervisor.py` holds `caffeinate -i -m -w` for its lifetime, tied to its pid.
- NordVPN and Cisco AnyConnect are login items. If either auto-connects, yt-dlp
  exits via a datacenter IP and hits the bot checks.

A sleep guard was added after `pmset` showed the Mac slept unbroken from
2026-08-09 23:48 to 2026-08-11 14:38 — **39 hours**, on battery. That assertion
cannot cover a closed lid or a machine on battery, so the gap is also *reported*:
no alert can be sent from inside an outage, and the first cycle after a wake is
the one moment it becomes reportable. A daily heartbeat covers the case where the
machine never comes back.

### Two Pythons, one truth

The shell's `python` is pyenv 3.10.14 against Apple SQLite 3.51.0. The pipeline
deploys on `.venv/bin/python` — Python 3.11.0 with bundled SQLite 3.38.4. Seven
tests fail under the former and pass under the latter (`asyncio.timeout`,
`rmtree(dir_fd=)` and langgraph `interrupt()` need 3.11; two ledger tests break on
Apple SQLite's WAL behaviour). A 14-agent verified diagnosis on 2026-08-18
established every one of them. A conftest guard has enforced it since.

### There is no cv2, numpy or Pillow, by design

Neither `opencv-python` nor `numpy` is in `requirements.txt` or installed in
`.venv`. Every video operation in `services/video_inpainting.py` and
`services/renderer.py` runs as an FFmpeg subprocess or is handed to the VSR / GPU
inpainting service.

This is architectural. `config.py` on `vsr_clean_plate_enabled` says that without
a clean plate "the fill is cv2 diffusion and looks like a blur" — the stack
deliberately moved off cv2-style fills toward plate-plus-homography recovery.

Do not write cv2/numpy code intended to run inside this pipeline, and do not
propose it as a fix; it cannot import. For ad-hoc analysis *outside* the
pipeline, `$HOME/.pyenv/shims/python3` (3.10) has cv2 4.10 + numpy 2.2.

### FFmpeg is not one decision

Measured 2026-08-12 while capturing watermark templates:

- `npx remotion ffmpeg` handles ordinary work — frame extraction, cropping,
  probing — and is the default for those.
- It **cannot** run the pipeline's own watermark prefilter: that build is
  configured `--disable-filters`, so it has no `fps` or `geq` filter and no
  rawvideo muxer.
- `/opt/homebrew/bin/ffmpeg` (8.1.1) does run that chain, via `FFMPEG_BIN=`.
- `manage_watermark_templates.py capture` worked from the repo venv with **no**
  `FFMPEG_BIN` override, so the tool resolves a working binary on its own. Do not
  add the override reflexively.

### Uptime monitoring

Two healthchecks.io checks since 2026-08-16, `youtube-to-tiktok` and
`tiktok-to-youtube`, named after the last component of each LaunchAgent label.
`UPTIME_PING_BASE_URL` in `.env` holds the project **ping key** — not a check
UUID and not an API key; both were dead ends. Delivery was verified by forcing a
`/fail` and watching the notification arrive.

The secondary agent must run with `--no-sidecars`. Without it both agents fight
over port 8787 and the loser respawns a dying dashboard every cycle.

### Disk pressure: check snapshots before deleting anything

`resource_min_free_disk_gb` defaults to 4.0 with no `.env` override, and the
preflight skips the cycle below it. One render transiently takes 3–4 GB of
scratch.

The 2026-08-18 reading that `tmutil listlocalsnapshots /` was empty **does not
generalise.** On 2026-09-03 the host had three `com.apple.os.update-*` snapshots
and a staged macOS Tahoe 26.6.2 update; Preboot had grown to 18 GB and free space
was 1.8 GB. Roy had deleted ~5 GB the previous day and it did not stay freed,
because deleting files a snapshot still references reclaims nothing. Installing
the update cleared all three snapshots and Preboot together and returned 77 GB.

So when disk is the binding gate, check in this order:

```bash
tmutil listlocalsnapshots /
diskutil apfs list            # Preboot over ~2 GB is the tell
softwareupdate --list
```

Only then ask anyone to delete their own files. The pipeline tree is 2.5 GB and
`runs/` about 300 MB, so cache eviction is working; `League of Legends.app` alone
is 38 GB.

### Migration to always-on hosting: assessed and declined

2026-08-16. Oracle Cloud Always Free (4 ARM cores / 24 GB) is the only viable
free host, but it is CPU-only, needs a cookie workaround for yt-dlp bot checks
from a datacenter IP, and output is capped by external blockers rather than by
uptime. Revisit if those clear.

### macOS screen recordings cannot be read

Files attached from `/var/folders/.../TemporaryItems/NSIRD_screencaptureui_*/`
are TCC-protected. `cp`, ffprobe/ffmpeg (even unsandboxed) and Finder AppleScript
all fail with "Operation not permitted". No CLI route works. Ask for the
recording to be saved to `~/Desktop` or the project folder first.

### The Anthropic key in the Keychain: what it protects and what it does not (2026-10-15)

With `LLM_PROVIDER=anthropic` or `SOURCE_VISION_PROVIDER=anthropic`, the key is
a generic password in the login Keychain (service
`com.alcarazattack.anthropic-api-key`, account `pipeline`), read at call time by
`/usr/bin/security find-generic-password ... -w` with no shell and stdout
captured. It is never in `.env`, the environment, argv, a log or a checkpoint.
Preflight refuses `ANTHROPIC_API_KEY`/`ANTHROPIC_AUTH_TOKEN` in the process
environment or `.env`, because `.env` is symlinked into every worktree and any
tool working there can read it.

The limits are real:

- **Any process running as this macOS user can run `/usr/bin/security` and read
  the item.** An item created by `security add-generic-password` without `-T`
  trusts `/usr/bin/security` itself, so reads through it do not prompt, and the
  login Keychain is unlocked whenever the user is logged in. The Claude Code
  deny rules and the PreToolUse hook stop Claude Code from running those
  commands. They do not stop malware, another agent, or a script.
- The spend guard (`services/api_spend.py`) bounds what *this pipeline* spends.
  It cannot bound anything else holding the key.

The backstops that actually limit damage are outside this machine: a key used
only by this pipeline, in a workspace with a monthly spend limit at or below
$100 set in the Anthropic Console, and rotation (revoke and re-store) whenever
the key may have been seen. `manage_anthropic_key.py status` shows only the
last four characters for checking which key is stored.

The Linux backend refuses on purpose. The Oracle VM has no designed secret store
yet; do not copy the key into its environment as a shortcut.

### The Anthropic key on the Oracle VM: systemd credentials (2026-10-16)

On Linux the key is a systemd credential: `/etc/credstore.encrypted/anthropic_api_key`,
encrypted by `systemd-creds` with the host key. The VM (Ubuntu 24.04, systemd
255, A1 shape) has no TPM (`systemd-creds has-tpm2`: `partial`, no firmware or
driver), so the host key at `/var/lib/systemd/credential.secret` is the only
binding. Consequences:

- Root on the VM can always decrypt it. So can anyone with the Oracle console.
- The blob is useless on any other machine, including a VM restored from
  backup. Re-enter the key after a rebuild; that is intended.
- The unit's user can read the decrypted copy. systemd 255 writes the file
  root-owned with mode 0400 and grants that user read access through a POSIX
  ACL (it only falls back to `chown` on a filesystem without ACLs), so `stat`
  shows group-read from the ACL mask. The backend accepts that shape only when
  the ACL names this user alone. A check that insisted on "owned by me, no
  group bits" would refuse every real credential.
- The service runs as `ubuntu`, the SSH login user, which also has
  `NOPASSWD: ALL` sudo. Any `ubuntu` session, human or AI, can therefore get
  the key through sudo regardless of where systemd puts the plaintext.
- A plain `ubuntu` process can also open the running credential, without sudo.
  Measured on the VM on 2026-10-16 with a dummy credential in a transient unit
  running as `ubuntu`: `/run/credentials/<unit>/` is a per-unit tmpfs
  (`ro,nosuid,nodev,noexec`) in the host mount namespace, the directory is
  `root:root 0550` with an ACL, the file `root:root 0440` with ACL
  `user:1001:r--`, mask `r--`, other `---`. A separate SSH shell as `ubuntu`
  opened it. So the plaintext is readable by every `ubuntu` session while the
  service runs; it is protected from other users and from backups, not from
  the login user.
- The same test confirmed the rest of the path: `systemd-creds encrypt
  --name=anthropic_api_key -` reads stdin and writes a `root:root 0600` blob;
  the first encrypt creates the host key `root:root 0400` and warns that it is
  "not located on encrypted media" (the boot volume is not encrypted; Oracle
  encrypts block volumes at rest on its side); the real backend read the dummy
  inside a `systemd-run` unit with the matching last four characters and
  refused outside one. All test state, including the host key it created, was
  removed afterwards.
- `docs/vm-service-user-plan.md` is the fix: a dedicated no-login service user,
  which only helps once `ubuntu`'s sudo needs a password.

The backstops are unchanged: a key used only by this pipeline, a Console spend
limit at or below $100, and rotation.

### Claude Haiku vision rejects most clips the Ollama gate passed — measured 2026-10-16

`replay_vision.py --execute` on the Mac's production audit store (run id
`vision-replay-20261016T031412Z`, 64 requests, $0.0336 charged against a $0.14
worst case): 19 candidates the Ollama gate had accepted, 15 of them approved by
a human or published. Claude assessed 17 (2 failed with a pydantic
`ValidationError` before a verdict) and, judged by the current gate thresholds,
rejected 13, including 11 of the 15 good clips. Ollama had rejected 1, and none
of the good ones. Agreement 5/17.

Claude's rejection reasons: "combined media quality score is too low" (6),
"did not confirm a point conclusion or reaction" (4), "unsafe zoomed or
distorted vertical framing" (3). The thresholds were tuned on qwen2.5vl's
scores, so this is at least partly calibration, not a worse model; the replay
output does not keep the raw scores, so which it is has not been measured.

Do not set `SOURCE_VISION_PROVIDER=anthropic` until the gate is recalibrated
against Claude's scores. The text provider switch is independent of this.

The sample only holds clips Ollama accepted, so it cannot show what Claude
would accept that Ollama rejected.

The Mac's production venv (main checkout `.venv`) did not have `anthropic`
installed on 2026-10-16; the replay ran with the worktree's venv and the same
commit. Install `requirements.txt` there before the Mac uses a Claude provider.

### Why Claude rejects them: content and inputs more than thresholds — measured 2026-10-17

Second replay with per-field scores kept (`vision-replay-20261017T201804Z`, 55
requests, $0.0283 charged; `--limit 18`, because 19 items reserved $0.1428
against a $0.14 approval). Of 18 items, 17 were good clips. 14 were assessed and
13 of those were good; Claude passed 4 of the 13.

- Ollama's scores carry no signal: video quality 7 on all 18, action 8 on 17,
  viral 9 or 10 on all. The thresholds were never really tested by it.
- Claude scores vertical fit 5 on 19 of 27 replies and never 6 on a first
  pass, so under the threshold of 6 every Claude clip depends on the framing
  confirmation. That confirmation discriminates: 6 of 8 replies said safe.
- All 4 unassessed items and 4 confirmations failed only on `string_too_long`
  (summary 501-526 of 500, evidence_text 204-259 of 200). Structured outputs
  move `maxLength` into the description and do not enforce it. One good clip
  lost a "safe" framing confirmation this way. Fixed on
  `claude/vision-free-text-clamp` by cutting free text to its limit.
- The quality-floor rejections are not threshold effects. With
  `SOURCE_ANALYSIS_MIN_SCORE=0` the same 4 good clips fail on "no active
  competitive tennis point": Claude describes a tribute montage, a post-match
  montage, an interview and a caption edit. The gate's single-live-point rule
  excludes content the operator approves.
- Frames are 4 over 20-30 s, about 7-10 s apart, and Claude repeatedly says
  they "span different game states". The Ollama-era action reassessment fires
  on 10 of 18 items and usually lowers the scores; on one good clip it removed
  a payoff (a handshake) that the first pass had seen.
- Four vision summaries call the 2x2 contact sheet "split-screen", one saying
  the split layout reduces framing. Whether that is a misreading or a real
  split-screen edit cannot be told without the frames, which are deleted.

Offline rescore, vertical-fit threshold 5: 6 of 13 good clips pass instead of
4. One of the two gains is the clip the text fix already recovers. The other
had a framing confirmation that called it unsafe. Not adopted: one clip is not
evidence, and no negative control exists in this sample.

No human-rejected clip exists to use as a negative control (2026-10-17): every
one of the 23 production `approval_worker_decision` events is an approval,
`runs/quality_reviews.sqlite` is empty, and the review registry and candidate
queue files do not exist at their configured paths. The only negatives are the
rejection cache's Ollama verdicts. It keeps `platform:source_id` and the
reason, not the URL or window; joining on the scraper cache recovers 5 vision
rejections with a URL, all from the one rights-granted account. Another 5 have
no URL anywhere on disk. So false accepts can be measured only against the
Ollama gate's judgment, not a human's.

### Third replay: inputs and wording help, the edit-format rule does not yet — measured 2026-10-17

`vision-replay-20261017T211901Z`, 74 requests, $0.0471 charged against a
$0.4599 ceiling. Same 18 audit items plus the 5 Ollama-rejected negatives, with
`ANTHROPIC_VISION_FRAME_COUNT=8`, `..._REASSESS_ONLY_WHEN_CONTRADICTED`,
`..._CONTACT_SHEET_WORDING` and `SOURCE_VISION_ADMIT_EDIT_FORMATS` on.

- All 23 were assessed; there were no validation errors, no swallowed
  confirmations, and no max_tokens stops.
- 7 of 17 good clips passed, against 4 of 13 assessed the run before. Vertical
  fit now reaches 6 on a first pass, and payoffs survive without the second
  pass.
- 3 of 5 negatives were rejected. Agreement with Ollama is 10/23.
- The edit-format rule gained no good clip. Rescored offline with it off: the
  same 10 good clips fail, and one fewer negative passes. Of the 10, 4 are
  caption edits stopped by the text gates that the rule deliberately keeps
  (persistent decorative text on 2; large obstructive text on 2, reported as
  framing because that check runs first). 3 have a viral score of 5 against a
  threshold of 6, and 3 fail the combined quality score.
- Viral threshold 5, rescored: 1 more good clip passes. Not adopted.

### Claude API spend: how the cap is enforced (2026-10-15)

Each request reserves a worst case before it is sent: one token per UTF-8 byte
of every text (system, schema, user), 4,784 tokens per image (Haiku 5.5
downscales above that), all priced at the highest cache-write rate the request
can trigger, plus `max_tokens` at the output rate. The reservation is refused if
it would cross the UTC-month (`ANTHROPIC_MONTHLY_BUDGET_USD`, default 90), UTC-day
(default 5) or per-run (default 1.50) limit. After the response it settles to the
cost in `usage`. A timeout, connection error, 5xx, cancellation or crash settles
at the full reservation; a reservation nobody settled counts at its full amount
forever and is reported as spent once stale. 400/401/403/404/413/422/429 settle at
zero, because the request was rejected before inference.

The SDK's own retries are off (`max_retries=0`) so one request is one
reservation. The scheduler will not start a run unless the run ceiling still
fits in all three limits, which means the last $1.50 of a month is never spent.

Pinned prices disagree with one reference: the migration brief gives Sonnet 5.5
cache reads at $0.10/M, while Anthropic's bundled API reference (cached
2026-10-06) says $0.20/M. The table pins $0.10 as briefed. Cache reads are the
smallest line item, so the error is small, but check the Console pricing page
and correct both the table and its test if $0.20 is right.

2026-10-15: the pricing page itself lists Sonnet 5.5 cache hits at $0.10/M
(0.05x input), so the pinned value is right and the bundled reference was
stale. Claude Opus 5.5 was added to the table from the same page ($4 in, $20
out, $5/$8 cache writes, $0.20 cache reads) for the metadata engine's analyst.

---

## Reading the instruments

### The audit store mixes test and production data

Per-thread `events.jsonl` files live in
`runs/.alcaraz-attack-pipeline-audit/<thread_id>/`. The top-level
`runs/audit.sqlite` is empty — a decoy.

**The test suite writes to the same store under `thread_id = "local"`, and it
dominates the counts.** On 2026-08-18 `revision_planned` showed 210 events, which
reads as a busy revision loop. All 210 were `thread_id = "local"`, evenly spread
across reasons (36/36/36/34/34/34) — that even spread is the giveaway that it is
parametrised test data rather than a human rejecting videos. Production had zero.

As of 2026-09-05 the same trap is still live at scale: 403 of 425
`revision_planned` rows are test data. `docs/next-steps.md` and the 2026-08-24
handoff both describe a "revision treadmill" derived from unfiltered counts. It
does not exist.

**Always filter `thread_id != "local"` before drawing any conclusion.**
Timestamps are UTC under the key `timestamp`, not `created_at`.

`approval_worker_decision` carries `approved`, `requested_approval`,
`feedback_categories` and `feedback_length` — but **not** the rejection `reason`,
so a missing revision cannot be diagnosed from it alone. Pair it with whether
`revision_planned` followed.

### Exit 21 is not a diagnosis

`EXIT_PIPELINE_ERROR` is the fallback in `_terminal_exit_code` for any run that
ends `FAILED` without `SCOUT_NO_CANDIDATES_LOG` in its logs. Reconstructed from
the per-thread audit, one code has covered: render failures, TikTok
unaudited-preflight refusals, YouTube OAuth refresh rejections, scout
`RuntimeError`s, and preflight failures with an empty reason.

`_record_discovery_funnel` derives `found_candidate` from that exit code, so the
funnel inherits whatever the exit code got wrong.

Corrected in the 2026-09-05 review: the numeric code remains compatible, but
`run_pipeline.py` now writes a sanitized terminal classification with route,
thread, stage, category, summary, and exit code. The scheduler consumes it only
when thread and exit code match the child it launched, preventing two supervisors
from borrowing each other's diagnosis.

### `preflight_failed` carried an empty payload — resolved

Historically, `preflight_node` caught every exception and emitted an audit event
whose payload was `{}`. The actual reason was written only to the state's `logs`
array, so it appeared in `latest_state.json`, never in `events.jsonl`. Reading
only the event stream made 40+ dead cycles look identical and causeless.

Preflight hard-requires two local Ollama models: `OLLAMA_MODEL` (`qwen2.5:7b`)
and `SOURCE_VISION_MODEL` (`qwen2.5vl:3b`), about 8 GB together. If either is
absent the cycle dies ~0.3 s in, before scout, and the supervisor reports exit 21
with no other signal.

This happened on 2026-09-04: the 2026-09-03 disk-full remediation emptied
`~/.ollama/models` (blobs at 20:44, manifests at 20:55) and all 43 cycles that
day failed with `required local Ollama model is not installed: qwen2.5:7b`.
Ollama itself was running and healthy — `/api/tags` returned `{"models":[]}`.

As of the 2026-09-05 review, `preflight_failed` carries a bounded, sanitized
failure class and message. `diagnose.py` also reads the structured terminal
handoff. For historical failures, continue to read `latest_state.json`
`logs[-1]`, then `ollama list`.

### `pipeline_completed` has two writers with different meanings

`run_pipeline.py` writes it with payload `completed_without_interrupt` — the run
finished without ever reaching approval. `approval_worker.py` writes it with
payload `approved` — the worker resumed the graph and it ran to the end. Reading
the event type alone will mislead.

### `render_completed` fired on failure — resolved

New runs emit `render_failed` separately and include whether source-watermark
repair was unworkable. Historical `render_completed` rows predate the correction;
the operations snapshot treats any such row with `error_message` as a failure.

### The audit trail is not at the configured path

It lives at `runs/.alcaraz-attack-pipeline-audit/<thread>/`, relocated by
`dedicated_storage_path`, not at the configured `runs/` path. A diagnostic that
checks the un-redirected path reports things missing that are present. That
produced one false "MISSING ledger" conclusion.

### The discovery funnel works — do not re-diagnose it as broken

On 2026-08-12 the real `scout_node` was driven end to end with twelve below-floor
candidates and `_record_discovery_funnel` recorded `view_floor: 12` correctly.

Two traps that already caused one wrong diagnosis:

- **`runs/last_discovery_reasons.json` is not evidence about the funnel.** It is
  now a single overwritten terminal handoff for the scheduler. Use the counted
  funnel ledger for trends and require matching thread and exit code before
  attributing the handoff to a cycle.
- **Check deployment timing before reading the ledger.** The corrected recorder
  only reached the live tree at 13:02:38 UTC on 2026-08-12, and the newest reason
  row was 11:56:54 UTC. Every row predated the fix. Compare file mtimes against
  `observed_at` before concluding anything.

Fixed 2026-08-12: three filter lines matched no pattern and were silently
discarded — the negative-verdict cache (now `previously_rejected`), the Telegram
same-day rejection (`reviewer_rejected`), and local media validation (folded into
`technical_quality`). The first matters most: it runs on every repeat cycle and
can remove most of the pool, so while it went uncounted whichever small live gate
survived read as the binding one.

All 32 pre-fix reason rows were deleted (backup beside the ledger as
`discovery_funnel.sqlite.bak-prefix-rows-20260812`). The 24 `discovery_runs` rows
were kept so barren-share history stays honest.

**Reasons are only written on a barren run (`exit 20`)**, so the table fills
slowly and an empty one is not a fault.

### Decoding `local analysis failed (ClassName)` rows

Pre-2026-09-02 rows record only the exception class. Verified by reproduction
2026-09-01:

- `(RuntimeError)` — a flaky yt-dlp TikTok download, "Unable to extract universal
  data for rehydration". Intermittent per request; the same video failed one URL
  and downloaded via another seconds later. **Not** fixable by updating: 2026.8.19
  was already the latest release that day. Since commit `012ae80` (2026-09-02)
  `_download_with_ytdlp` makes up to 3 attempts with ~2 s/4 s backoff when the
  extractor output matches "unable to extract", so a `(RuntimeError)` row written
  after that merge means all three attempts failed, not one unlucky request.
- `(ValueError)` — the deliberate hard gate, "source bitrate is too low to
  preserve detail".

Rows written after the 2026-09-02 merge describe themselves; the decode ring is
only needed for older ones.

---

## Renders

### Render loss is the largest measured leak, and it is invisible to the funnel

As of 2026-09-05: **66 of 131 render attempts carried an error.** Each one
discards a candidate that had already passed preflight, discovery, the quality
gates, rights, vision and the strategist — the whole expensive part of a cycle.
Median failure burns ~17 minutes of the only machine in the system; the worst
burned 302.

41 of the 66 are `TimeoutError: source watermark timing analysis timed out`.

The discovery funnel cannot see this class of loss by construction. **When output
is low, count render failures from the audit directory before instrumenting
discovery further.**

### Two timeout knobs, and the obvious one is wrong

The timeout that actually fires on a watermark scan is
`SOURCE_ANALYSIS_TIMEOUT_SECONDS` (default 120, raised to 600 live) — the wall
clock on the ffmpeg pass. `SOURCE_WATERMARK_DETECTION_BUDGET_SECONDS` (default
30) governs how much *footage* is scanned, so **raising it makes a timeout
strictly more likely.**

Measured 2026-08-17 on a real source: the whole-frame mask pass costs 5 s for 10 s
of footage and 13 s for 30 s when it runs alone. A 13-second scan does not blow a
120-second cap; when it does, the box is contended. That is why the
`machine_saturated` pre-gate is the fix and raising the timeout is not.

### The mask pass costs the same whatever the source is

Measured, so nobody re-derives it. Decode is ~5 % of the cost:

| | 24 s of footage | full mask pass |
|---|---|---|
| 1080×1920 decode only | 0.5 s | |
| 2160×3840 decode only | 1.7 s | |
| 1080×1920 full pass | | 9.6 s |
| 2160×3840 full pass | | 10.9 s |

Over a 72-second window, H.264 took 31.6 s against HEVC's 31.6 s. The per-pixel
`geq` threshold dominates and runs *after* the `scale` to 1080×1920, so neither
source codec nor resolution meaningfully changes the bill.
`_WATERMARK_SCAN_REALTIME_FACTOR = 2.4` is a good constant.

The natural reading of two failing HEVC sources is that HEVC decodes too slowly
for the budget. It is false, and it is an expensive day to spend.

### Hypotheses eliminated by measurement

| Hypothesis | Verdict |
|---|---|
| `geq` after full-frame `scale` is slow; reorder `fps=4` first | **Wrong.** 1.85 s → 1.28 s. 1.4×, not 10×. |
| Raw-video `pipe:1` deadlocks the reader | **Wrong.** `communicate()` drains both pipes concurrently. |
| Wrong ffmpeg binary / stripped env via `_resolve_runtime_executable` | **Wrong.** Production path: 1.58 s, rc=0, 10.3 MB read. |
| CPU contention with a concurrent Remotion render | **Wrong** for the sequential await — it runs before any render. **Right** for machine-wide load. |
| HEVC decode cost | **Wrong**, see above. |

Three benchmarks all landed at ~1.6 s and **every one used the wrong input** — a
finished 1080×1920 render or a cleanplate, never a real cached download. That
mistake was made three times. Do not repeat it. Note the source cache TTL is 24
hours, so run `diagnose_watermark.py` immediately after a `render_failed`, not
days later.

### The 60 fps change was a live regression

Median wall-clock for a *successful* render went **3.3 min (30 fps, n=37) to
23.0 min (60 fps, n=8)** — 7× against a 1200 s timeout, so the median render
exceeded the limit and the survivors were the lucky tail. Failure rate went ~23 %
to **53 %**.

Reverted 2026-08-17. The 1200 s timeout was deliberately kept, giving ~6× the
30 fps median.

**The frame rate is declared twice** — `_RENDER_FPS` in `services/renderer.py`
and `ALCARAZ_EDIT_FPS` in `watermark/src/AlcarazEdit.tsx` — and they are pinned
together by `tests/test_render_fps_coupling.py`. Changing one alone puts the
sign-off at the wrong moment on every video without failing anything else.

Raise it again only when renders are not the constraint.

### Render temp dirs leak to /tmp

Every Remotion render writes frames to `/tmp/react-motion-render<rand>/` — one
`element-NNNN.jpeg` per frame, ~800 KB each at 1080p — plus
`/tmp/remotion-v4.0.486-assets<rand>/` and
`/tmp/puppeteer_dev_chrome_profile-<rand>/`.

When the render is killed these survive: `terminate_process_tree` SIGKILLs every
descendant immediately and gives the direct child a 1.0 s grace, which is neither
catchable nor long enough to unlink ~2,000 JPEGs. Measured 2026-08-18: **6
orphans from 11 render attempts over 14–18 Aug, 3.3 GB**, ~0.66 GB/day.

**They are evidence, not just garbage.** The frame count says where the render
died: 1,950 frames is a complete 30 s/60 fps render killed during stitch or
cleanup; 128 and 245 frames are deaths in the first seconds. Two distinct failure
shapes. Read the counts before deleting them.

Swept since 2026-08-18 by `CacheMaintenanceService` before every run. Three
things that cost a round each:

- `lsof +D` reports zero open descriptors on a *live* render's directory, because
  Remotion writes each JPEG and closes it. Use the process table.
- Matching `renderEdit.mjs` as a substring of the process table is too loose —
  the shell you use to check for a render matches too, so the sweep silently
  never runs. Require a whole argument ending `/renderEdit.mjs`.
- Under launchd there is no `TMPDIR` (the LaunchAgent passes only HOME, LANG,
  PATH) so everything lands in `/tmp`, but an interactive shell *does* set one —
  so the same code run by hand looks elsewhere and reports zero, which looks
  exactly like a clean machine.

**The general lesson, which is not about Remotion:** a function that resolves real
filesystem paths on its own is unsafe to call from a test. Two tests here called
maintenance with only a `runs_dir`, so when the service resolved `/tmp` itself,
one full `pytest` run deleted the orphans off the live machine.

### Video quality is capped by the sources, not the encoder

Measured 2026-08-13 across 12 real candidates:

- All active sources are TikTok → YouTube Shorts. The pipeline re-downloads other
  people's TikTok edits, already 2–3 generations from broadcast.
- Best formats TikTok serves: **399 k–1597 k**, h265. `@example_creator_a` is the worst
  of the pool (720×900, 399–560 k across every recent post); `@example_creator_f` and
  `@example_creator_g` post 1440×1080 / 1080×1080 at ~750–1600 k.
- yt-dlp is already picking the best available format, verified per video with the
  pipeline's own selector. There is no better stream being missed.
- The final encode was never the problem: output runs 5.5–10.4 Mbps at CRF ~18.
  Raising bitrate only spends bits preserving mush.

**Do not tune encoder settings hoping for sharper output.** The only change that
raises the quality floor is sourcing better footage.

Fixed 2026-08-13, all verified by a full render: Remotion was tagging output
BT.601 full-range (`yuvj420p`/`pc`/`bt470bg`) against limited-range BT.709
sources, causing real colour and contrast shift — fixed with
`colorSpace: "bt709"` in `watermark/scripts/renderEdit.mjs`. Also
`jpegQuality: 100`, because the default 80 cost ~43 dB PSNR.

The 2026-08-13 14:36 UTC upload (`youtube.com/shorts/FakeYtId002`, the one that
looked worst) came from `@example_creator_a` at 720×900 / 356 kbps, which the contain
fit then **enlarged 1.5×**. It got in because `.env` sets
`SOURCE_MIN_LONG_EDGE_PIXELS=880`, well under the 1280 default — 900 clears it by
20 px. `source_min_video_bitrate_bps` (default 600 k) and
`source_max_upscale_factor` now both reject that exact file.

`source_max_upscale_factor` gates on the enlargement the composition will
actually apply rather than a raw pixel count. At 1.0 it drops every
`@example_creator_a` post (all 720×900) and leaves `@example_creator_f` and `@example_creator_g`
untouched — one of six healthy accounts, and the one matching the channel name,
so that is a supply trade to revisit.

### ML upscaling: measured, so nobody re-runs it blind

2026-08-16, on the real 356 kbps source. Real-ESRGAN `realesr-general-x4v3`
(4.7 MB), hand-written SRVGGNetCompact against the existing torch 2.13 + MPS in
`.venv-vsr` — no `basicsr` install, which does not build against torch 2.x.
Weights are not vendored.

- **Throughput 1.14 fps end to end** — ~800 ms/frame fp32, 650 ms fp16. That is
  ~12 min per 30 s source, ~10 min at fp16. fp16 is only a 1.23× win.
- **Quality is good where it matters and bad in one place.** Court lines, net mesh
  and banner text resolve properly; a player close-up sharpens with no waxiness,
  because a large subject gives the model real signal. Distant crowd faces smear
  into featureless blobs — the one visible cost.

`SOURCE_UPSCALE_RESCUE_ENABLED` is currently `false`.

### Do not delete `watermark/`

A cleanup on 2026-08-20 deleted the whole Remotion project from the main
checkout — `src/`, `package.json`, `node_modules/`, `out/` — while following the
watermark notes' instruction to trash a `_to_delete/` folder. launchd renders from
there, so every render would have failed once the posting window opened. Restored
with `git restore -- watermark` plus `npm ci`; the Trash had already been emptied,
so the extracted frames were only recoverable because the `.mov` survived.

**If the pipeline ever starts failing at the render step for no code reason,
check that `watermark/src` and `watermark/node_modules` still exist.**

---

## Watermarks: detection

### Detection is template-matched, and templates are per account

Nothing happens until the operator captures one template per source account, from
a clip where the mark is fully drawn:

```bash
python manage_watermark_templates.py capture --account <handle> \
  --video <clip.mp4> --timestamp <seconds> --box X:Y:W:H --dry-run
```

An account with no installed template is never scanned and never edited. A
drifted template means silent no-ops, not false positives.

### The capture box is in fit coordinates, not source pixels

`--box X:Y:W:H` takes coordinates in the **normalised 1080×1920 contain-fit**,
not the video's own pixels. For a 2160×2880 source: `x_fit = x_src/2`,
`y_fit = y_src/2 + 240` (the pad). Getting this wrong captures background instead
of the mark.

Real population limits are `_WATERMARK_TEMPLATE_MIN_PIXELS = 300` and
`(1080*1920)//20 = 103680`. Densities on verified templates run 0.09–0.37; a thin
serif mark legitimately sits near the bottom.

**Two mistakes that look like success:**

1. A low-resolution download. A 360×640 file reported as 1080×1920 yields a box
   that dry-runs at 227 px and is rejected. Always download with
   `-f 'bestvideo[height>=1080]+bestaudio/best'` and confirm dimensions by ffprobe
   on the file before deriving any coordinate.
2. A box that clips the glyphs. If the captured bbox matches the requested box on
   all four sides, the box is cutting the mark rather than the mark defining the
   mask — widen it until the reported rows self-terminate inside the box.

Always `--dry-run` first, then open the generated `*.preview.png` and confirm it
shows only the wordmark. Court paint or a scoreboard left in the mask gets matched
as if it were part of the mark.

### These marks are transient and semi-transparent

Typically ~3 seconds, once per clip, often past the 17-second mark. **A
single-video check cannot establish "no watermark"** — one three-second mark past
17 s is invisible to a clip that ends at 13 s. Four accounts previously cleared as
unmarked turned out to carry marks.

Because they are semi-transparent, the pixel under one is
`alpha*mark + (1-alpha)*moving background` and is never frozen. Freeze-based and
median-difference detectors miss them entirely while firing on slow motion.
**Persistent-edge lift works**, because edges survive alpha blending.

**Validate a detector by injecting a synthetic mark**, not only against a known
one. A gate tuned to thin outlined text silently dropped bold text while the
known-mark control still passed.

Whole-clip persistence misses transient marks; a sliding-window version is too
noisy to use as a detector (34 components on one example_creator_d clip). What actually
worked was eyeballing a contact sheet at several timestamps, then confirming with
a per-pixel min-stack over frames.

### The blob run split — why templates "found nothing"

`_watermark_residue_blobs` in `services/renderer.py` grouped residue by giving
each row a single interval spanning its leftmost and rightmost lit pixel. Anything
sharing a scanline with the mark fused into one blob however far away, the blob's
origin windows blew `_WATERMARK_ANCHOR_BLOB_BUDGET = 1024`, and the windows
holding the true origin were dropped — so the scorer was never offered the right
placement and the account's own installed template "found nothing".

Fix: `_watermark_row_runs` splits a row into runs by walking set bits (cost
proportional to run count, not width), merging runs closer than
`_WATERMARK_ROW_RUN_GAP`. `_watermark_residue_blobs` then places one interval per
run instead of one per row.

**The gap is a two-sided constraint and 24 is too small.** It must exceed the
widest gap *inside* one mark — these marks have detached parts (the travelling
bar; the synthetic mark in `tests/test_renderer_watermark.py` hangs a rule 50 px
off its strokes) and a detached part is what holds a blob open across the row gaps
between strokes. Split it off and every piece falls under
`_WATERMARK_ANCHOR_MIN_BLOB_SHARE = 0.30` and nothing seeds. It must also stay
under the distance to unrelated residue (341 px measured). **64** clears both;
55–300 behaves identically. At 24 the whole suite passes except
`test_a_second_variant_finds_a_mark_the_first_one_misses`, which is the canary.

Verified on `@example_creator_d` / `FakeYtId003` with the stored template and stock
constants: 0 regions before, `1 region 17.25–22.25 s box=(401,1438,282,112)`
after, in 23 s wall — within 12 px and 0.25 s of a box that took four hand-tuning
runs to find.

### Which accounts actually carry a mark

Audited across 17+ clips with a detector validated against both a known mark and
synthetic injected marks.

| Account | What is on screen | Verdict |
|---|---|---|
| `@example_creator_d` | MADE BY EXAMPLE_CREATOR_D | mark, ~3 s at t≈19–21 s, 2 of 4 clips |
| `@example_creator_r` | EXAMPLE_CREATOR_Q | mark, 4 of 4 |
| `@example_creator_f` | example_creator_f | mark, 4 of 4 |
| `@example_creator_g` | EXAMPLE_CREATOR_G | mark, 4 of 4 |
| `@example_creator_n` | example_creator_r | mark, persistent — the only always-on one found |
| `@example_creator_a` | NATIONAL BANK, ATP TOUR, tournament scorebug | broadcast only, nothing to remove |
| `@example_creator_b` | narrative captions + BNP Paribas + emoji stickers | nothing to remove |
| `@example_creator_h` | centred caption text | nothing to remove |
| `@example_creator_m` | real handle "EXAMPLE_CREATOR_M", box (256,492,64,11) in 576×576, every frame | mark exists, undetectable — see below |

`example_creator_a` and `example_creator_b` were checked across seventeen distinct clips and
found nothing. That bounds the marked fraction at 15 % of the catalogue at 95 %
confidence; a rate like `@example_creator_d`'s is excluded at P = 2e-6. Ruling out 5 % would
need 49 clean clips, not worth the runtime while every video passes a human gate.

**`example_creator_m`'s mark is too dim for `_watermark_mask_filter`.** That filter lights
a pixel on `lum>170` with neutral chroma, or `lum>60` with strong chroma.
EXAMPLE_CREATOR_M is neutral grey peaking at **luma 73–104** against a surround of 19–57 —
genuinely light-on-dark, but nowhere near 170, so zero qualifying pixels on almost
every frame. It also inverts polarity: on bright scenes it is *darker* than its
surroundings (205 vs 224). Lowering the brightness floor globally is unsafe: it
changes every account and risks firing on broadcast furniture. The supported
path is now an explicit per-account `.wmcontrast.pgm` template captured with
`--local-contrast`; it uses absolute local detail and leaves the normal detector
unchanged. This is capability, not calibration evidence: do not enable it for
`example_creator_m` until its captured mask, marked controls, and same-account clean
negative have passed the private canary.

**Do not capture templates for the accounts marked "nothing to remove".** Their
persistent screen-fixed content is the broadcaster's graphics or the edit's own
captions. A template there teaches the pipeline to erase content it must not
touch.

Template audit, 2026-08-31, one clip each through the production scan:

| Account | Mark on the clip? | Detector | Note |
|---|---|---|---|
| `example_creator_n` | yes | 2 regions | healthy |
| `example_creator_e` | yes, bright | was 0 → fixed | template was stale; recaptured |
| `example_creator_f` | none (caption edit) | 0 | correct |
| `example_creator_r` | none (caption + broadcast) | 0 | correct |

### The 2026-10-23 TikTok sources: one mark, and templates cannot follow it

Audited 2026-10-24, five clips per account (the newest five of eight for
`example_creator_p`), contact sheets plus `tools/detect_overlay.py`. Marks last about
3 s and a single clip cannot prove absence, so these are verdicts on this sample.

| Account | What is on screen | Verdict |
|---|---|---|
| `example_creator_p` | centred burned-in captions | captioned edit, no template |
| `example_creator_k` | lyric-style text over cuts from many sources | captioned edit, no template |
| `example_creator_s` | landscape compilations, subtitles, an ATP Tour broadcast bug | captioned edit, no template |
| `example_creator_d_` | heavy subtitles; its own "MADE BY EXAMPLE_CREATOR_D" tag for about 1 s, moving between clips | captioned edit, no stable mark |
| `example_creator_p` | dim grey italic wordmark near bottom-centre on nearly every shot, plus an end card | own mark, not removable by template |

`example_creator_p` draws the wordmark at 0.12-0.15 of frame width and 0.85-0.91 down,
differing per edit. Templates do not follow it:

- Two `--local-contrast` captures from two clips each matched only their own
  clip and found nothing on three other example_creator_p clips.
- `capture --scales 0.85,0.92,1.08,1.15` (PR #12) over both captures, ten
  templates, still found nothing on the three held-out clips. The scale range
  covers the measured widths, so the mismatch is in the glyphs, not the size.
- It matched 3 of 20 control clips (two `example_creator_k`, one `example_creator_d_`). Each hit sits
  on the edge between the black letterbox and the picture, where there is no
  text; the dense variants (fill 0.434 of a 0.45 limit) light on the edge.
- Scans ran 5-7x slower: 30-53 s against 5-8 s for 25-36 s clips, and 118-156 s
  against 17-21 s for a 61 s clip, on the Mac. The default
  `SOURCE_ANALYSIS_TIMEOUT_SECONDS` is 120 s and the VM measured about 2.3x slower
  than the Mac on renders.

Disposition: `example_creator_p` stays out of `SOURCE_WATERMARK_CLEANUP_ACCOUNTS`; its
marked clips keep being rejected. Do not retry larger scale lists. A route would
need a different detector (for example masking letterbox edges out of the
local-contrast mask, which removes the false positives but not the misses),
and it would still need held-out clips and a strict canary.

### A creator who redraws the mark at a different size needs scale variants

Measured 2026-10-24 on `example_creator_p`: the grey italic wordmark is 0.12-0.15 of the
frame width and sits 0.85-0.91 down, differing per edit. Two local-contrast
templates captured from two clips each matched only their own clip and found
nothing on three other example_creator_p clips. The matcher compares a fixed mask at
IoU 0.6, so a 15 % size change is enough to miss. Position is not the problem:
anchors are seeded from residue blobs.

`manage_watermark_templates.py capture --scales 0.85,1.15` installs the capture
plus one resampled variant per size (`<handle>@s085`, `@example_creator_o`). Variants cost
matching time only, no extra ffmpeg pass. This is capability, not calibration, and it did not pass for `example_creator_p` (see the section above):
prove the variants on held-out clips and the account's clean negative control,
under the strict canary, before the account is added to cleanup.

### Captioned narrative edits should be rejected, not repaired

Confirmed for `example_creator_b`, YouTube Short `FakeYtId004`, 2026-08-16. Some
discovery-target creators publish **fully captioned narrative edits**, not raw
match footage: player-name cards, story captions, red-circle annotations, emoji
stickers and flash transitions running continuously across the whole clip. There
is no clean 30-second window anywhere in such a source.

The vision gate samples only `SOURCE_VISION_FRAME_COUNT=4` frames and on this
source returned `large_obstructive_text=false`,
`persistent_decorative_text=false`, `foreign_watermark_visible=false` — all three
wrong. That is where the run was lost.

Advancing the clip start past one graphic just lands on the next one. **The
correct disposition is rejection.**

Before adding a creator to `SOURCE_WATERMARK_CLEANUP_ACCOUNTS`, check whether
their edits are captioned narratives — adding them *suppresses* the
foreign-watermark rejection and admits sources that should be rejected. `scdet`
cannot see these cards (first scene change was 11.2 s); the in-repo
`services/macos_vision_ocr.swift` resolves them to ~0.1 s.

### ~~The OCR engine is tesseract, and the Vision path is dead here~~ — fixed 2026-09-05

Historically, `MediaAnalyzer._native_ocr_text` tried **tesseract first** and only fell through
to `services/macos_vision_ocr.swift` if tesseract is absent. `outputs` is appended
even when stdout is empty, so any successful tesseract invocation returns and the
Vision block never runs. tesseract is installed at `/opt/homebrew/bin/tesseract`,
so the macOS Vision path is dead code on this host.

The two engines do not agree. Measured 2026-08-16 on the probe frames of source
`FakeYtId004`: macOS Vision reads the burned-in cards and sponsor boards cleanly
("ČILIĆ", "RADO", "Emirates"); tesseract (`--psm 6` + `--psm 11`) returns pure
noise on the same frames — none of those strings, plus junk tokens like "pose"
that differ frame to frame.

This killed a proposed OCR-based clip-start guard. Measured with Vision it looked
precise to ~0.1 s; run through the engine the pipeline actually uses it shifted
the start only 0.5 s, leaving the graphic fully on screen, and because the noise
tokens vary per frame it would have fired spurious shifts on essentially every
source.

The production path now pins `SOURCE_CREATOR_TEXT_OCR_ENGINE=macos_vision` and
does not change engines based on installed binaries. Tesseract is available only
when explicitly configured. The burned-in-caption gate is calibrated against
known creator-caption strings and representative scoreboard, sponsor, and
broadcaster text fixtures; OCR-positive caption evidence cannot be cleared by
the model's broadcast-graphics confirmation.

---

## Watermarks: removal

### There is no neural inpainting model installed

Measured 2026-08-18. `third_party/.../models/` holds only a README, there are no
`.pth`/`.ckpt`/`.onnx` weights anywhere, and `onnxruntime` is not installed in
`.venv-vsr`. The mode names mislead:

- `sttn` → `STTNInpainter`, which is **not STTN**. Its own docstring says
  "Temporal Background Exposure… falls back to cv2.inpaint only for pixels masked
  in every frame". TBE copies the background from *other frames*.
- `lama` → `LAMAInpainter`, four-tier: ONNX > OpenCV5 DNN > PyTorch > cv2. With no
  weights it lands on per-frame `cv2.inpaint`.
- `propainter` exists in the backend registry but `config.vsr_mode` is
  `Literal["sttn","lama"]`, so it is unreachable without widening that.

**Why the repair once looked worse than the watermark.** The mark sits on a
broadcast scoreboard whose digits change, so TBE's "background from another frame"
is a *different scoreboard*. Measured in the wordmark band at 13.075 s, TBE
introduced 1,815 near-black pixels not in the source (5,795 vs 3,980) — the black
blobs eating the "15". `lama` introduced none (3,962 vs 3,980) and is visually
equivalent on plain court. `VSR_MODE` switched sttn → lama on 2026-08-18. Note
`VSR_LICENSE_REFERENCE` still says "STTN-TBE" and no longer describes what runs.

The remaining artifact is a soft blur band where the mark was, from cv2 on pixels
no frame ever exposes. Only a real model fixes that. MPS is available (torch 2.13,
`mps.is_available()` True) so a GPU path exists — but GPU is irrelevant while
there is nothing to run on it. **Adding LaMa weights is a licence decision, not
just a download.**

### The answer was to stop filling at all

Resolved 2026-08-18 (`ba45809`). Three ranked routes, cheapest and safest first:

1. **Move the edit window off the mark** (`_clean_window_shift`) — already
   existed, free and perfect, fails when the clean stretch is shorter than the
   clip needs.
2. **Frame it out** (`frame_crop_clearing`) — the mark sat in the bottom 15.7 % of
   the reference frame, so cropping removes it with no fill to judge. Bounded by
   `source_mark_max_crop_share` = 0.2.
3. **Repair**, gated at `vsr_max_introduced_darkness` = 0.02.

This is *not* the cut the renderer already rejects in a comment there — that one
removes the mark's **span**, this removes a strip of **frame**, and the render
letterboxes anyway.

Two traps found building it:

- H.264 refuses odd dimensions and silently rounded a 1213 px crop to 1212. Safe
  that time, but the other direction leaves a row of the mark in frame, and the
  detector never runs again after the crop. **Round toward the mark yourself.**
- The gate must compare **every frame**, not samples. The blob artefact is a spike
  lasting about a quarter second, and four spread samples reported 0.3 % for a
  repair that peaks at 8.0 %.

**The post-render verifier only asks "is the stored wordmark shape still
matchable".** A black blob is not the wordmark, so it passes, and bad repairs
ship. Any quality gate here has to measure plausibility — dark pixels introduced
that no neighbouring footage contains — not template absence.

### The example_creator_e mark is a wipe bar, and masking is the wrong tool for it

Measured 2026-08-18. A vertical bar sweeps the band **three times** — left to
right, back, then right again — replacing the broadcast "MONTRÉAL" with
"EXAMPLE_CREATOR_E", then a return sweep brings in "MADE BY". Tracked at 20 fps over source
x 310–770: median 120 px/s, **peak 940 px/s**. The 4 fps scan therefore samples it
30 px apart typically and up to 235 px apart at speed, against a bar about 10 px
wide. It cannot be tracked by per-scan-frame masking, and raising the scan to the
render's frame rate is 15× the cost of the heaviest step in the chain.

### Where the remaining repair damage comes from

Re-ran the real path 2026-08-18 against `example_creator_e` source `fb5b0674…mp4`
(1080×1540, 60 fps). Detection is healthy: region 4.750–10.500, box
(320,1331,440,134), 20 footprint spans whose areas rise 11626 → 20880 → 7377,
which is the wipe animation typing in and erasing itself.

Three defects remain, and they are not the ones from the day before:

1. **At the animation's tail the match latches onto the venue's own lettering.**
   By 9.50 s the mark's glyphs are gone from the source, yet the footprint still
   claims 7,942 px — tracing the letters of the broadcast "MONTRÉAL" banner. Same
   band, same white, same weight. VSR erases them, so the output reads "MOṆṚÉAL"
   with smears. ~10 % of the box changes by >16 luma at times when there is
   nothing left to remove; baseline outside the region is 0.5 %.
2. **The wipe bar is outside the template shape**, so with
   `SOURCE_MARK_REFINE_PER_FRAME=false` it survives the repair intact.
3. **Per-frame lit-pixel union covers the bar and then swallows the banner.** With
   refine on: 345 spans merged to 42 adds, 689 KB. The bar is correctly inside the
   mask at 7.75 s, but at 9.50 s the mask is a slab over the whole MONTRÉAL banner
   — 30,312 px against 7,942 unrefined. The gate refuses it. "Lit pixels in the
   band" cannot separate bar from banner when the background is itself bright text
   in that band.

The clean plate is not the damage source: with `VSR_CLEAN_PLATE_ENABLED=false` the
tail damage is the same size (mean |d| 7.02 vs 7.39, 4.2 % vs 4.1 % of pixels
changed) — the plate only changes *what* replaces the erased text, restoring real
"TRÉAL" instead of cv2.inpaint mush. Keep it on.

### A full-path canary cannot pass with an empty cleanup allowlist

Measured 2026-09-11. The three-fixture private inventory passed its cold
detector far enough to recover the expected `example_creator_c` region, then the full
renderer returned no `source_mark_resolution`. The configuration explained the
apparent disagreement: `SOURCE_WATERMARK_CANARY_ENABLED=true` while
`SOURCE_WATERMARK_CLEANUP_ACCOUNTS` is empty. The direct cold check bypasses the
runtime allowlist; `render_video` correctly does not.

`manage_launch_agent.py verify` failed with `canary did not exercise repair` and
left the running service untouched. Do not fix this by adding `example_creator_c` solely
for the test. Either deploy a verified repair policy before re-enabling the
account, or disable the full-path canary for as long as cleanup itself remains
disabled. The two settings must express one coherent policy before restart.

### The current `example_creator_c` catalogue has no strict repair control

Measured 2026-09-11 in an isolated worktree with the production detector,
`clean_plate_local`, the exact installed template, the active exact-route rights
grant, and `SOURCE_WATERMARK_QUALITY_PROFILE=strict`. All 16 currently cached
profile entries long enough to supply a 30-second edit were downloaded and cold
scanned. Six contained the creator mark and ten were clean. The existing two
private marked fixtures already failed strict repair. Three additional real
marked sources were run through the complete repair verifier:

- TikTok `7000000000000000019`: 73 subject-contact frames, 68.87% overall
  removal, 85 area-residual frames, 155 contrast-residual frames, 16 seam
  frames, 10 flicker frames, and three coverage gaps.
- TikTok `7000000000000000020`: all 316 marked frames failed subject and
  containment checks, peaking at 17,262 subject pixels and 99,259 pixels beyond
  the allowed box margin.
- TikTok `7000000000000000018`: the closest result at 99.51% overall removal,
  but it still changed subject pixels in 39 frames, left contrast residue in 31
  frames, and introduced seams in 19 frames.

The remaining marked long source, TikTok `7000000000000000021`, carries the
mark twice over player close-ups and is not a plausible strict clean-plate
control. Do not weaken the gates or promote one of these fixtures. The next
useful input is an exact, time-aligned clean master for a marked source (the
closest candidate is `7000000000000000018`), or a new licensed real marked clip
whose mark does not overlap a player, scoreboard, court lettering, or a cut.
Keep cleanup and the production canary disabled until that input passes the full
repair/render/rescan gate.

### The clean-plate backend, and every knob it derives

Deployed 2026-08-23 (`c4dcdf8`, merge `9a01b2f`).
`VIDEO_INPAINTING_BACKEND=clean_plate_local`, `CLEAN_PLATE_PYTHON_BIN` pointing at
`.venv-vsr`.

`CleanPlateLocalAdapter(ProPainterAdapter)` shells `tools/clean_plate.py` into
`CLEAN_PLATE_PYTHON_BIN`, which **must be absolute** — a bare name resolves to the
pipeline's own python, which has no cv2 by design.

**Coverage is only some of the live discovery accounts.** Repair needs the account
in `SOURCE_WATERMARK_CLEANUP_ACCOUNTS` *and* a captured template. Check this
before concluding the backend is broken on some clip.

**Every clean_plate knob is derived, not configured.** Box and window come from the
detected region; frame-count knobs are held in seconds and resolved against the
probed fps (persistence 0.2 s, hold 0.67 s); `--max-core-component` comes from the
widest *timeline span*. Derived values landed within 12 px and 0.25 s of four runs
of hand tuning.

Two traps found by measurement, both counter-intuitive:

- **Do not widen `--start/--end` by the hold as well as passing `--hold-frames`.**
  Donors are drawn from outside the working window, so widening pushes the pool
  away from every target. It took the worst frame's guessed share from **0.00 % to
  16.2 %** — pixels no donor saw, diffused instead of recovered.
- **Derive the component cap from one span, not the union footprint.** The union
  covers the travelling bar's whole path: 10,321 px against a widest span of 7,967
  and a real peak core of 4,633. Using the union gives 20,642, high enough for a
  player's kit to fit under.

**The subject tolerance is deliberately 0** (`CLEAN_PLATE_MAX_SUBJECT_PIXELS`). It
cannot be inferred: on `FakeYtId003` a *sound* repair peaks at 1,665 px across 20
frames because the mark genuinely sits on a sliding scoreboard, while the erasure
the gate exists to catch peaked at 1,560 px across 5. Same magnitude, opposite
meaning. At the default this clip is refused and falls back.

**The darkness bar does not apply to this backend and was removed from its path.**
`introduced_darkness` counts pixels the repair turned dark against a source that
still contains the mark, so removing bright lettering scores high *for working*:
56 % measured, and still 43 % with the mark's own footprint masked out because the
glow reaches past it. Replaced by a gate on the tool's own `worst_guessed_pct`
(`CLEAN_PLATE_MAX_GUESSED_SHARE`, default 0.05) — the share of a frame that was
invented rather than recovered, which is what that bar was reaching for. A sound
repair reports 0.00 %.

Measured cost, M1/16 GB, 1080×1440@60, 5 s region: repair ~301 frames in ~9 min,
verify ~3 min, **~12 min total** — against an 1800 s scheduler SIGKILL for the
whole cycle. `CLEAN_PLATE_TIMEOUT_SECONDS` defaults to 900 per pass.

### Clean-plate defaults assume 30 fps and a small mark

Measured 2026-08-22 on `example_creator_d` / `FakeYtId003` (1080×1440, **60 fps**), mark box
`393,1186,288,124`, on screen 17.55–22.18 s. Three defaults are scale-dependent
and silently leave the mark behind:

- **`--max-core-component 2500`** drops a connected bright blob bigger than this
  as "scene content, not lettering". On this clip the *solid single-line*
  "EXAMPLE_CREATOR_D" state is one ~4,500 px blob — glow bridges the glyphs — so the whole
  wordmark was dropped and that phase came out **untouched** while every other
  phase was removed to `mark_after = 0`. The symptom is a clean removal with one
  contiguous stretch of total failure, not a uniformly weak result.
- **`--core-persistence 12`** (default 5) — the unit is *frames*, so at 60 fps the
  default is a 0.083 s window and a moving white shoe holds still inside it and is
  accepted as mark. Scale it: 5 frames at 30 fps = 12 at 60 fps.
- **`--hold-frames`** — also frames. At 60 fps the default 6 is 0.1 s, far too
  short for a mark that fades in and out over ~0.5 s; the fade tail is undetected
  and leaks. 40 frames (0.67 s) bracketed it here.

**`--shadow-reach` is a two-sided knob, not a safety valve.** Lowering it from 70
to 22 to stop a player's leg being swallowed cost more than it bought: it also
narrows the exposure ring (inner 1.3×, outer 2.5× of it), so the fill stopped
matching the surrounding court and left a visible rounded-rectangle outline. Fix
subject bleed with `core-persistence` instead and leave reach near 40–50.

**How to localise a failure:** run the repair, then read
`per_frame[].mark_before` / `mark_after` out of `verify_removal.py --report`. That
column localises the failure to a frame range in one pass; the summary percentage
does not. A "55 % removed" verdict here meant "one animation phase completely
missed", not "everything half-done".

### A `source_watermark` revision rides entirely on the template scan

Diagnosed 2026-08-18 from run `1dbdfded83b94e57924076b34539d5f6`.

`plan_revision` returns `route="render", brief=None` for `SOURCE_WATERMARK` — it
is the one reason that **edits nothing**. So the only thing that can make the
re-render differ is the renderer's own template scan finding the mark. When the
stored template does not match, both renders are byte-identical (measured: same
46,789,515 bytes, same `content_sha256 0ff1ae24…`), the fingerprint guard fires,
and ~17 minutes of render is spent to hand back the same file.

**Reviewer-named seconds cannot rescue it.** "seconds 2-6" parses correctly and
persists to the feedback store, but
`_extend_detected_regions_with_learned_intervals` only *widens a region the scan
already found* — deliberately, per its docstring. Timing says *when* the mark is
up; a repair needs *where*.

Note the gates that were **not** the problem: `example_creator_e` *is* in
`SOURCE_WATERMARK_CLEANUP_ACCOUNTS`, and
`feedback_requires_clean_source_substitution` was False, which also means
watermarked sources are not excluded from re-selection — the same source and
identical render came back on a later thread. The pipeline believes it can repair,
so it keeps picking the source.

Fixed 2026-08-18: `repair_ineffective` now threads from the approval worker
through the resume payload into `plan_revision`, which retires the footage and
routes to `strategy` instead of ending the run. The fallback render is charged
under a separate `purpose="fallback"` reservation key.

As of 2026-09-05 this is still where the revision loop goes: 20 of the 22
production `revision_planned` events are `source_watermark`.

---

## The sign-off asset

Since 2026-08-20 the mark every video carries is
`watermark/AlcarazAttack_watermark_ALPHA.mov` — ProRes 4444 + alpha, 1215×2160,
60 fps, 286 frames (4.767 s), built in DaVinci Resolve/Fusion. Orange, oblique,
Orbitron Black. `AlcarazAttack_watermark.comp`, `READ_ME_watermark.md` and a
VP9/alpha cut at `watermark/assets/channel-mark.webm` are all tracked; `awm4/`
(286 RGBA stills) is gitignored and re-extractable from the master with one ffmpeg
call.

**`AlcarazMadeBy.tsx` is no longer on the delivery path.** Root still renders it
as standalone black/green/alpha files for hand-editing, and that is all. Do not
spend time matching its type to a competitor's — that question is settled in
Fusion now.

**Placement is Resolve Transform zoom 0.62**, meaning the asset's canvas is drawn
at 62 % of the delivery width. The mark itself is only an 805×175 band inside
1215×2160, so at 1080 wide the visible band is ~444 px, about 41 % of frame width.
The asset's notes also say "42–45 % of frame width" and pair a 31 % floor with zoom
0.58; those two cannot both be right and the zoom is the figure that was checked
on screen.

**The expensive gotcha: `<OffthreadVideo>` takes the width of whatever encloses
it, whatever `style.width` says.** Setting an explicit pixel width on the video
silently drew the mark at 0.63 of its intended size — and off-centre, because it
was the wrong size inside a box built for the right one. Nothing errors. Size the
*parent* and give the video `width: "100%", height: "100%"`.

Also: `transparent` is required or the alpha composites on black, and Remotion's
alpha path is WebM/VP9 — ffmpeg needs `-pix_fmt yuva420p -auto-alt-ref 0` to write
it and an explicit `-c:v libvpx-vp9` to read the alpha back for verification.

The asset is imported (`import src from "../assets/channel-mark.webm"`) rather
than fetched with `staticFile()`. It has to be: the renderer points `publicDir` at
the per-run work directory so the staged source video can be found, so anything
reached through `staticFile()` would have to be copied in every run. Remotion's
bundler treats `.webm` as an asset module, so an import travels with the bundle.

**Two constants mirror across languages**: `_CHANNEL_MARK_SECONDS` in
`services/renderer.py` must equal `MARK_ASSET_FRAMES / MARK_ASSET_FPS`, pinned by
`tests/test_channel_mark_duration_coupling.py`. `channelMarkFrameScale` has a 0.75
floor because the cover path hands the mark whatever window the source's mark
occupied, which can be longer than the asset.

---

## Discovery and sources

### The 30-second output floor became the live source-supply bottleneck

Measured across the three barren production runs on 2026-09-13: 9 of the 12
sources that reached local media analysis were rejected because the native clip
could not supply a 30-second edit. Six of those sources were 20.4–29.5 seconds;
they had already cleared metadata and rights and now deserve the remaining
semantic gates. The other three were below 20 seconds and remain excluded.

`SOURCE_SHORT_EDIT_RESCUE_ENABLED` therefore opens a bounded 20–30 second tier.
Thirty-to-forty-five-second sources still rank first, long-source mining retains
its configured 30-second target, footage is never padded or replayed, and every
rights, technical, vision, watermark, render, and human-approval gate remains.
The analysis and negative-verdict cache versions changed with the policy so the
17 cached rejections visible in the latest barren run do not conceal newly
eligible sources. YouTube's current Shorts rules accept vertical uploads up to
three minutes and impose no 30-second minimum.

An isolated post-deploy replay then fetched the exact previously rejected source
`7000000000000000017`: the real media and local-vision path accepted its 29.546
seconds at 84.2/100, and the strategist produced one 0.0–29.546 second clip at
1.0× playback. No padding, looping, rendering, review message, or publication
occurred in that verification.

### Handle drift is per platform

`example_creator_a` is a live TikTok handle that 404s on YouTube, where the channel is
`example_creator_b`. On TikTok the creator moved from `example_creator_b` to `example_creator_a` and
from `example_creator_d` to `example_creator_c`. The alias map in `run_pipeline.py` exists for exactly
this and had no entry for months.

Measured on the live route, primary tier, after adding it: **12 fetched and 0
usable before, 24 fetched and 11 through both the quality and rights gates
after**, between 500 k and 4 M views apiece.

### Do not edit the LaunchAgents with uninstall + install

That regenerates the plists from defaults and previously pointed both agents at
dead handles. Use `manage_launch_agent.py install` with explicit `--route`,
`--discovery-mode`, `--accounts`, and `--no-sidecars` for the second route, then
confirm with:

```bash
plutil -extract ProgramArguments json -o - <plist>
```

### The view floor binds, and it binds unevenly

`MIN_SOURCE_VIEW_COUNT=15000` is the largest single discovery rejection bucket.
Every one of `example_creator_c`'s 12 YouTube uploads is below it — that channel's YouTube
presence is far smaller than its TikTok one — while on `example_creator_b` it costs
nothing. **Tune it per route; do not lower it globally on one route's evidence.**

### The exhaustion guards were computed from the wrong end

Two guards decide the primary tier was blocked for a reason that forbids widening
the search. Both were computed from the candidates left at the *end* of the chain
rather than from what did the rejecting.

"Excluded only by reuse-rights" counted the candidates that reached the rights
filter — already past every quality gate — so whenever the last survivor happened
to be unlicensed, the whole pool read as rights-only. "Held only by age" had the
same shape.

The live log that exposed it: 12 below the view floor, 3 below the engagement
floor, 6 past the age ceiling, 2 inside the min-age hold, and one Wimbledon clip
without a grant. **One rights rejection in 24**, and the backup tier — which holds
rights and yields 7 usable candidates when queried directly — was never tried, nor
was the fallback search. No TikTok post had been proposed since 5 August.

The intent of both guards is unchanged and right: a rights rejection must never
widen the search, and a scheduling hold is not exhaustion. Each now requires that
the reason it names accounts for **everything** that went.

### Tournament identity: three lists had drifted

The OCR was working perfectly. Courts spell out the **title sponsor**, not the
tournament: a real cached clip reads "Western & Southern" in four frames of four,
and the event list held neither that sponsor nor Cincinnati.

There turned out to be **three** independently maintained lists of tournaments,
all drifted: the grounding check could not recognise Toronto, so a correctly read
tournament was dropped as ungrounded, and the same-moment search vocabulary had
never heard of Cincinnati, so the tournament was discarded before reaching the one
query that most needs it. All three now derive from one list in
`services/tennis_calendar.py`, which depends on nothing and already owns
tournament identity.

This was **not** a grounding problem, so nobody re-derives that dead end: the
grounding check governs players, events and outcome terms only, so a bare year was
never what got rejected. The missing tournament was.

### The pre-edited-format gates missed a finished third-party edit

On 2026-08-12 a Kyrgios vs Čilić clip from Queen's reached the TikTok upload page
carrying a third party's burned-in captions — *"LOOKING INTO HIS BOX…"*,
*"ANOTHER MESSAGE TO HIS BOX"*, *"BRO'S PLANNING SOMETHING."* Two gates should
have stopped it:

- `REJECT_PREEDITED_SOURCE_FORMATS=true`, but `source_looks_preedited` reads title
  and description metadata, and the source was titled "Bro forgot he was in a real
  match 💀" — nothing about a compilation.
- Vision reported `large_obstructive_text: False` and
  `persistent_decorative_text: False`. The second pass,
  `_request_creator_text_confirmation`, exists to clear those flags when text is
  just broadcast furniture, and it cleared genuine creator captions.

The 2026-09-05 gate uses the fact that burned-in captions **OCR cleanly** — large,
level, high contrast — while broadcast noise OCRs as labels or garbage. Its rule
requires sentence-like prose cues and is covered by creator-caption positives
and broadcaster, scoreboard, sponsor, and tournament negatives. It is narrower
than a general word-count heuristic so sponsor boards do not starve discovery.

### The negative fixture set has to be rebuilt

`scratchpad/wf/neg/N3_1.mp4` was byte-identical to a example_creator_m TikTok post and
served as clean footage in the detection gate. The clips are gone from disk and
were never committed, so the set cannot be re-scored — it has to be recaptured.

It did not disturb the calibration: the 0.346 margin came from `N2_4` against
example_creator_l, and `N3_1` was only ever scored against `example_creator_c` and `example_creator_e`,
whose marks it genuinely does not carry. What was overstated is the claim that
0.346 held "against any installed template" across eight clean negatives. **It
rests on seven.**

---

## Review, feedback and Telegram

### One bot token is one exactly-once update stream

Telegram `getUpdates` delivers each update **once**: passing an offset permanently
deletes everything below it. Two consumers over one bot token cannot hold private
cursors.

**The wrong hypothesis, so nobody spends a night on it again.** It looks like
`feedback_worker.py` steals approval button callbacks, because it calls
`registry.advance_cursor(update_id + 1)` for every update including
`callback_query` ones it does not handle. It cannot do that during an approval:
`_poller_lock` (a blocking `flock`, no `LOCK_NB`) is taken in `services/telegram.py`
and wraps the **entire** approval flow — the video send and `_wait_for_review` — so
the feedback worker is blocked for the whole approval window. Verify the lock's
*scope* before blaming the other consumer.

**The actual bug, fixed 2026-08-18.** `_wait_for_review` seeded a private
`offset = None` and never persisted it. So it swallowed the whole unacknowledged
backlog on its first poll and acknowledged it, and left `registry.cursor()`
pointing before the approval window at updates Telegram had already deleted.
Reviewer feedback typed outside its own prompt replies was lost permanently.

Fix: `HumanApprovalService` takes an optional `cursor_store` (structural
`UpdateCursorStore`, lazily defaulting to `TelegramReviewRegistry`), seeds from
the shared cursor and persists each advance; `advance_cursor` clamps with `MAX(…)`
in SQL so neither consumer can rewind.

**A late tap is unusable, not merely late.** Each dispatch mints a fresh
`approval_id = uuid4().hex` and `_wait_for_review` only matches
`approve:{approval_id}`. After a timeout and re-dispatch, only the **newest**
message's buttons do anything — tapping the older one is silently ignored.

**Tests driving `_wait_for_review` must set `telegram_review_registry_path`.** It
opens the registry now, so an unset path writes the *production* store — the
`Settings(extra="ignore")` trap. `test_telegram_feedback.py` and
`test_telegram_video.py` were both missing it.

### The original "renders used up, no video processed" complaint

Reported as renders consumed by failures. They were not — they were spent on
videos that rendered successfully, went to Telegram, and were discarded when
nobody pressed the button inside the then-1-hour window. Six
`approval_worker_timeout` events on 2026-08-22 alone. Two compounding bugs, both
closed: the worker gave up after `telegram_approval_timeout_seconds` and exited
while Telegram's buttons stayed on screen forever; and the feedback worker
advanced the shared cursor past every update, destroying the late tap.

Zero `approval_worker_timeout` since 2026-08-22 17:51.
`TELEGRAM_APPROVAL_TIMEOUT_SECONDS` is now 21600 (6 h).

### The feedback classifier is polarity-blind

`classify_feedback` in `services/reviewer_feedback.py` is a regex keyword matcher.
`SOURCE_WATERMARK` fires on `\bwater\s*mark(?:ed|ing|s)?\b` alone, so "the
watermark is gone now" and "usually we shouldn't crop to hide the watermark"
classify identically to "there is a watermark bottom right".

**What that cost, 2026-08-18.** `_reject_blocking_feedback` in
`approval_worker.py` used to flip any approval whose text classified as
`SOURCE_WATERMARK` into a rejection. The note "For this video it was acceptable to
crop it to hide the watermark but usually we shouldn't do that" — written while
*approving* the video — silently discarded a finished render. Fixed by making the
Approve press authoritative (`_reconcile_feedback_categories`) and downgrading the
veto to a chat warning (`_watermark_warning`).

**Still live, and usually harmless.** Categories feed
`learned_preference_instructions`, which activates a rule on `count > 0`
regardless of whether the review was approved or rejected. So a purely positive
mention still switches its standing rule on. For watermarks that rule is worth
having on anyway; be wary of it for categories where it is not.

**Do not try to fix this with negation regexes** — polarity and tense in free prose
will not survive that. If a category ever needs to gate an action, gate it on a
tapped button, not on classified prose.

### The reject reason has its own column now

Resolved 2026-09-01. `reviewer_feedback` has a nullable `reason` TEXT column
written by `_record_review_feedback`, and `categories_json` is built reason-first
by `_merge_categories` (reason > caller-settled > classified).

Hardening added on review, all pinned by tests:

- A reason-less upsert (the feedback worker writes every late reply with
  `reason=None`) keeps the stored reason instead of nulling it.
- An unrecognised stored reason degrades to no-reason instead of failing every
  `FeedbackStore` construction.
- **The schema stamp stays `user_version = 1`.** The column is additive and
  detected by name; 2 is accepted and healed back to 1. Never re-introduce a stamp
  bump for additive columns: the 2026-08-26 partial deploy that stamped 2 broke the
  still-running v1 feedback sidecar for five days, logged only as
  `telegram_request_failed` RuntimeErrors.

Still true and load-bearing:

- `categories_json` is a **derived view**: `refresh_classifications` rebuilds
  text-bearing rows from reason + prose with `explicit=[]`, so a caller-settled
  category that is neither the reason nor prose-derivable dies on the next store
  construction. Latent — no current producer.
- Historical `[]` rows are recoverable with `tools/backfill_reject_reasons.py`,
  run from the main checkout (`--repo` defaults to the script's own checkout, i.e.
  a worktree if run there). Last run 2026-08-24 against production.
- A reason-categorized row's prose is no longer guaranteed to be about that
  reason, so `watermark_intervals` can mine second-ranges from unrelated notes;
  contained today only because the renderer's detectors are template-gated.

**Read the reviewer's stated reason from the `reason` column, never from
`categories_json` order alone.** Historical rows may still carry `reason NULL`.

---

## Publishing

### The TikTok "draft" route lands in the Inbox, not Drafts

The route `/v2/post/publish/inbox/video/init/`, terminal status
`SEND_TO_USER_INBOX`, publish ids prefixed `v_inbox_file~`, does **not** write to
the TikTok app's Drafts folder. TikTok stores the file and sends the creator an
in-app **notification in the Inbox tab**; they tap it to open the editor and
finish the post. Profile → ☰ → Drafts stays empty forever — that folder is local
to the phone and no API writes to it.

TikTok's own reference says it outright: creators "must click on inbox
notifications to continue the editing flow in TikTok and complete the post."

`SEND_TO_USER_INBOX` ends only the foreground approval request. The publish id
remains valid for `/v2/post/publish/status/fetch/`: after the creator acts, that
endpoint reports `PUBLISH_COMPLETE` and may include a public post id; provider
failures report `FAILED`. `tiktok_handoff_worker.py` polls each ledger row still
marked `drafted`, promotes confirmed completions to `success`, and leaves failed
handoffs in `needs_reconciliation`. Do not describe Inbox delivery as the last
observable state.

On 2026-08-24 a missing TikTok post was reported. Nothing had failed — ledger row
17 (thread `1d9faaa7…`, 2026-08-16, publish id
`v_inbox_file~v2.7000000000000000014`) recorded a clean `drafted` and the audit
`publish_completed` confirmed it. The pipeline's own wording sent them to the
wrong screen: the approval prompt, the review card, the digest nudge, the
docstrings and `docs/next-steps.md` all said "drafts". Fixed in `a159d94`.

**Never call this route's destination "drafts" in anything a human reads** — say
Inbox, and say it will not appear under Drafts. The internal state name
`PublicationState.DRAFTED` and the ledger's `'drafted'` status keep their names on
purpose; the SQLite CHECK constraint and stored rows depend on them, so rename the
prose, not the state.

Retention: TikTok documents a 1-hour expiry on `upload_url` but none for the
notification. On 2026-08-24 the user's System Notifications still listed both
uploads, including the 08-16 one, 8 days unactioned. The notification reads "Your
content from Alcaraz Attack Pipeline is ready / Edit your video before sharing to
TikTok."

Note the account also holds drafts the pipeline has no record of at all (an Aug-12
Kyrgios clip), so **the ledger cannot answer "what is actually in TikTok"** — ask
the operator.

### YouTube performance collection was never broken

The store held 6 snapshots, not 2, and `{"collected": 0, "due": 0}` was the correct
reading at the moment it was sampled: no window was open. The real defect was that
a window closing unpolled was lost permanently, which cost 2 of 8 possible
snapshots.

Collection now stays open 48 hours past a window, and scoring is normalised by a
snapshot's actual observed age so a late reading cannot outrank a punctual one on
raw view growth.

Windowed metrics come from the Analytics **day series**, which is historical, so a
window opens once its days settle and never closes. Downtime delays a measurement
instead of destroying it.

**The Analytics API had never been enabled for the Cloud project**, so every
analytics column in every snapshot was null since the first run. 403 sat in the
optional-status set, which is right for one video and wrong for a project-wide
outage. `_snapshot_quality_score` weights retention and subscribers gained, so both
terms had always been zero and the learned instructions were ranking on view count
alone. A project-wide 403 now raises and alerts.

---

## Channel performance

Measured 2026-09-05 across the 14 published Shorts with mature 72-hour windows
(91,372 views). Supersedes the 2026-08-17 reading of 8 videos / 27,571 views.

### Subscriber conversion is the constraint, not views

29 subs from 91,372 views = **0.032 %**, against 0.5–1.0 % for a healthy Shorts
channel. Subs gate *both* monetization tiers (500 for fan funding, 1,000 for ads).
At 0.032 % that is ~3.1 M views; at 0.5 % it is 200 k — roughly three years versus
two months at current output. **Nothing else available is worth 17×.**

A subscribe cue landed 2026-08-17 (`watermark/src/subscribeCue.ts`, on the
delivery path). The five videos since run 0.0348 % against 0.0282 % before — a
23 % lift on n=5, which is not yet evidence. Re-measure at n≥10.

### Source account is worth ~5×

| Account | Videos | Mean views | Best |
|---|---|---|---|
| `example_creator_c` | 4 | 15,716 | 23,306 |
| `example_creator_a` | 9 | 3,148 | 9,528 |
| `example_creator_e` | 1 | 173 | 173 |

Nearly controlled for channel growth: 12 Aug `example_creator_c` 7,522 vs 13 Aug
`example_creator_a` 2,267.

`example_creator_a` is also the worst source in the pool on quality and the only one
that needed the 12-minute upscale rescue, so `SOURCE_MAX_UPSCALE_FACTOR=1.0` would
drop the weakest performer and the rescue cost together — weigh that against thin
supply and the name match.

### Two-player hooks are worth ~4×

Two named players: 23,306 / 19,845 / 12,190 / 9,528 / 7,522 / 2,267 / 2,117.
One named player: 3,930 / 3,302 / 3,000 / 1,932 / 1,263 / 997.

A rivalry framing with an action verb beats "<player> rally" every time in this
sample. The top four all name two.

### Retention rose sharply in late August

64.6 % mean average-view-percentage before 2026-08-19 (n=9) against 83.9 % after
(n=5). Too small to attribute; recorded so the next reading has a baseline.

### How to apply

Treat subscriber conversion as the monetization metric, not views. Recompute from
`youtube_performance_snapshots` before acting — the channel changed character
between 12 and 17 August (best video 1,933 → 11,300, retention 45–66 % → 74–82 %),
so any figure older than that is stale.

### The YouTube title rule is measured, not chosen

Across 40 videos from the two reference accounts: the median title is 4–5 words,
18 of 20 name a player, 40 of 40 end in a single trailing emoji, and none asks a
question. An earlier draft of the growth plan described the optimizer as asking a
question; the measurement replaced that, and the prompt has said "never ask a
question" since.

**Do not hardcode a trend finding into the platform rules.** On 2026-08-24 the
trends argued for 9-plus-word titles and for asking a question, against this rule.
The trend sample was 21 recent uploads for the length claim and 4 for the question,
drawn from other channels; the prompt rule was measured on the accounts being
modelled. Cross-channel movement is a reason to offer the model a choice, not a
reason to overwrite a first-party measurement.

### Viewer availability is morning-heavy and varies by weekday

Measured 2026-09-15 from YouTube Studio's trailing-28-day "When your viewers
are on YouTube" heatmap, shown in the channel's Montreal local time (GMT-0400).
The brightest hourly blocks are Sunday 08:00–14:00, Monday 10:00–11:00,
Tuesday 10:00–13:00, Wednesday 10:00–12:00, Thursday 10:00–11:00, Friday
08:00–12:00, and Saturday 09:00–14:00. The intervals use an exclusive end: a
bright 13:00 block becomes an end time of 14:00.

YouTube's own note on the chart says publish time is not known to directly
affect long-term performance. Use these windows to improve the chance of an
active initial audience, not as a causal engagement claim. The scheduler now
supports these as weekday overrides in `America/Toronto`; the single global
window remains only as a fallback for an omitted day.

### The digest proposes, it never applies

The scout's account list is *pooled* before ranking, so reordering `--accounts`
applies nothing. `PREFERRED_SOURCE_ACCOUNTS` is the knob that acts on a
per-account finding. It sits in `source_quality_sort_key` below every per-video
signal and above the engagement tail: it separates candidates the per-clip signals
already called equal, and never promotes a visibly worse clip.

If a future digest argues the account effect should outrank clip quality, move the
term above `source_viral_potential_score` — deliberately, and with the reason
written down, because that is the placement that can cost a render on a weaker
source.

---

## External blockers

Three things cap output that no code change can fix. **Check these before
proposing engineering work to raise output; they dominate anything in the
codebase.**

### TikTok Content Posting API audit — not submitted

Publishing no longer degrades to a private post; it is refused outright:

```
HTTP 403 Forbidden (unaudited_client_can_only_post_to_private_accounts)
```

The error requires the **account** be private, not the post, so
`TIKTOK_PRIVACY_LEVEL=SELF_ONLY` does not satisfy it. Nine July posts went up
forced-private; 5 and 11 August failed outright. **The channel's lifetime visible
TikTok output is zero.** Credentials are healthy, but an audit alone is not the
missing piece: TikTok's current guidelines also exclude this cross-platform,
private-operator product shape.

Everything else on the route is verified working: a live `creator_info` query
returns `alcarazattack` with `PUBLIC_TO_EVERYONE` among its privacy options,
preflight passes, discovery finds candidates, the render completes and the Telegram
approval arrives. The 403 is the last step and the only failing one.

The route no longer burns a cycle to rediscover this. Since 2026-09-06 preflight
refuses Direct Post for every TikTok destination in this graph, regardless of
`TIKTOK_CLIENT_AUDITED`, because account state cannot make a cross-platform
repurposing product eligible. The lower-level publisher remains available for a
future separate creator-original product.

**The audit is no longer the only route, verified 2026-08-14.** The draft (inbox)
endpoint returned HTTP 200 with a real `upload_url` and `publish_id` from this
*unaudited* client, so drafts are open while Direct Post stays refused.
`video.upload` was added to the grant that day; scopes are now `user.info.basic`,
`video.upload`, `video.publish`, refresh valid to 2027-08-14. It completed
end-to-end on 2026-08-16.

Note that `docs/tiktok-audit/app-review-payload.md` judges the *full* audit blocked
on product grounds — cross-platform copying, and being a private operator tool —
which no paperwork or domain purchase fixes. **The draft route is the realistic
path to TikTok output.**

A draft is not a publication: it lands as `drafted`, never `success`, so it counts
as *spent* for source dedup but not toward any visible-post total.

### ~~Google OAuth consent screen still in Testing~~ — resolved 2026-09-06

Testing-mode refresh tokens expire every 7 days. When it lapses, all YouTube
publishing stops — and YouTube is the only channel producing visible posts.

This has fired twice. Once on 2026-08-12, costing one cycle
(`Preflight failed: youtube OAuth refresh was rejected (HTTP 400)`), recovering by
itself. And once as a **full week-long outage**: the last successful refresh was
2026-08-24 18:39 EDT (token store mtime matches the last healthy verdict to the
second); every check after returned `oauth_refresh_rejected` and both supervisors
skipped every cycle at the OAuth pre-gate. No run dirs, no budget writes.

The consent screen moved to `In production` on 2026-09-06. The missing Branding
fields were completed with the existing public policy site at
`https://roy-elia.github.io/alcaraz-attack-policies/`, and the operator
attestation was then enabled in the deployed environment. The existing token
remained healthy. On 2026-09-07 Verification Center exposed a separate branding
failure: Google does not consider that homepage registered to the signed-in
operator. Search Console ownership and branding re-verification are still
required. Data Access also listed zero configured scopes, so its "verification
not required" status did not describe the four scopes used by the working token.

A fresh authorization was attempted after the transition and stopped at
Google's unverified-app warning. That safety screen was not bypassed, so the
working token was left intact. A later isolated authorization produced a
continuous verification demo without replacing the production token.

**The token then stopped refreshing on 2026-09-07, confirmed and recovered
2026-09-11.** Its access token expired and the refresh endpoint returned
`invalid_grant`, stopping the production TikTok-to-YouTube route at preflight.
This was not a return to Testing mode: the audience remained in Production, but
that credential was no longer usable. A replacement operator authorization was
written on 2026-09-11 and the health worker returned `ready`.

On 2026-09-12 the verification package was completed: Search Console showed the
exact homepage URL-prefix as verified, the three least-privilege scopes and
justification were saved, and an unlisted continuous demo was attached. The
submission questionnaire was answered truthfully as personal use because this
is a single-operator local tool for one owner-controlled channel. Google refused
the submission on that basis: Production personal-use apps are not reviewed and
continue to show the unverified warning during a new authorization. The demo was
made Private after the refusal. The supported operating state is now explicit:
keep Production to avoid Testing's seven-day authorization expiry, set
`YOUTUBE_OAUTH_PERSONAL_USE_ONLY=true`, keep
`YOUTUBE_OAUTH_SCOPE_VERIFICATION_COMPLETE=false`, and revisit verification
only if the product genuinely serves external users. This is a verification
ineligibility, not a publishing blocker and not permission to report the scopes
as approved.

The health worker now retains only an allowlisted provider reason such as
`invalid_grant`, caches persistent operator failures for one hour, and keys that
latch to the token revision. This prevents a bad credential from hammering the
endpoint every cycle while ensuring a newly written token is checked
immediately. Operations also separates a live LaunchAgent from a route that can
actually pass its hard gates.

Token health, consent-screen state, scope-verification state, and personal-use
eligibility are reported separately. The console states are operator
attestations because Google's token response exposes none of them.
`operations.py status`, the loopback dashboard, and `authorize_youtube.py`
suppress the inapplicable scope-verification action only when
`YOUTUBE_OAUTH_PERSONAL_USE_ONLY=true`; they never report the scopes as approved.
The same surfaces report TikTok Inbox completion or Direct Post product
ineligibility.

### Relocation — resolved

Roy moved and lives on Montreal time as of 2026-08-26. The `.env` transition
(`Asia/Nicosia` → `America/Toronto` at 2026-08-25T04:00:00Z) was real and fired
cleanly: live settings resolve `scheduler_timezone_at(now) = America/Toronto`, the
Mac is on America/Toronto, and both supervisors started with the transition lines
already in `.env`, so no restart was needed. Posting window is 17:00–20:00 Eastern
(21:00–00:00 UTC in summer). Montreal and Toronto share the IANA zone.

Two footnotes:

1. `.env` still reads base = Nicosia plus the transition pair — functionally
   permanent-Toronto, cosmetic only. Folding it means setting
   `SCHEDULER_TIMEZONE=America/Toronto` and deleting **both** transition lines; the
   validator rejects `after == base`.
2. When EST starts 2026-11-01 the window becomes 22:00–01:00 UTC, so the
   scheduler's UTC-day discovery budget and cadence counters reset mid-window at
   19:00 EST. The post cap counts from *local* midnight so visible posting stays
   1/day; worst case is extra discovery spend in the 19:00–20:00 EST hour.

### Datacenter IPs need TikTok impersonation; YouTube yt-dlp is bot-walled — measured 2026-10-11

Measured with `probe_source_extraction.py` (the pipeline's own discovery
command, metadata only) from a GitHub-hosted Ubuntu 24.04 ARM64 runner, i.e. a
datacenter IP like the Oracle VM's, in the `oracle-deploy-smoke` workflow:

- TikTok profiles `example_creator_a`, `example_creator_c`, `example_creator_e` **without**
  impersonation: all three fail, `Failed to parse JSON` on an empty body.
- The same three **with** `--impersonate chrome` (curl_cffi 0.16.0): 25 entries
  each, about 2.5 s per profile.
- YouTube channel discovery via yt-dlp (`atptour`, `wimbledon`): "Sign in to
  confirm you're not a bot". Publishing to YouTube uses the Data API, not
  yt-dlp, so this only matters for features that read YouTube through yt-dlp
  (YouTube-sourced routes, clean-source substitution, fallback search).
- From the Mac's home IP, TikTok works either way (3/3 with and without).

yt-dlp's TikTok extractor already requests impersonation on some calls whenever
curl_cffi is importable, so installing it is itself a behaviour change; that is
why it lives in `requirements-impersonation.txt` and is paired with
`TIKTOK_DOWNLOAD_IMPERSONATION_ENABLED`. Oracle's IP ranges were not measured.

### From Oracle, list TikTok by secUid; the profile page is what fails — measured 2026-10-14

From the Oracle VM (ca-montreal-1), impersonation on, curl_cffi 0.16.0,
yt-dlp 2026.08.19:

- Profile URL (`https://www.tiktok.com/@<handle>`): 0 of 6 listings, every one
  "Unable to extract secondary user ID". The scraper maps that to
  `profile_restricted`, which is why both accounts were parked.
- `tiktokuser:<secUid>` with `--impersonate chrome`: 15 of 15 raw listings, then
  9 of 9 through `probe_source_extraction.py` with `TIKTOK_ACCOUNT_SEC_UIDS`
  set, 25 posts each. Same fields, `uploader` included. Without impersonation
  the same URL fails with an empty JSON body.
- A real video download from the VM with impersonation: 4.9 MB, no error.
- The Mac's home IP is not immune: the profile URL listed 1 of 3 accounts in the
  same hour. The secUid route avoids the page that fails in both places.

yt-dlp's handle path scrapes the secUid from the profile page and then calls the
same post-list API, so the output is identical. A secUid survives a rename;
the scraper now reports a mapped secUid whose posts carry another uploader
instead of returning an empty profile.

Also measured the same day:

- YouTube through yt-dlp from the Oracle IP: "Sign in to confirm you're not a
  bot" on channel listing and on search. On the TikTok-to-YouTube route this only
  reaches the clean-copy replacement, which has never fired in production
  (0 matches for its log lines across the main checkout's `runs/`).
- The VM's `.venv-vsr` has cv2 5.0.0 and numpy 2.4.6 and passes the
  clean-plate installation check, so watermark repair is available there.
  `VSR_REPO_DIR` in the VM `.env` still names a Mac path; clean-plate does not
  use it.
- A real Remotion render (the opt-in `tests/test_renderer_integration.py`,
  32 s of 1080x1920 output) took 176 s on the VM pinned to 2 cores and 76 s on
  the Mac: 2.3x. Memory in use peaked at 4.7 GB. A synthetic x264 encode
  suggested 4x, so do not size timeouts from encode benchmarks. That test
  currently fails on both machines with top-band luma 16.0 against an expected
  < 1; it is out of date, not host-specific.
- Oracle halved the Always Free A1 allowance on 2026-06-15 to 1,500 OCPU-hours
  and 9,000 GB-hours a month (2 OCPUs, 12 GB). The VM, created 2026-10-10, is
  3 OCPUs and 18 GB.

### Do not conclude the codebase has nothing left to give

That inference was wrong on 2026-08-13, and it is still wrong. Half of all render
attempts fail, each discarding a candidate that had already passed every gate. See
[Renders](#renders).
