---
owner: roy-elia
status: active
last_updated: 2026-11-23
source_of_truth: local
tags: []
---
# External uptime ping

## The gap this closes

`services/uptime_heartbeat.py` already reports outages, and its docstring records
the two that cost the most: eleven days missing between 25 July and 5 August
2026, and 39 unbroken hours between 9 and 11 August that took a published
Short's 72-hour measurement with it. Both were reported *afterwards*, by the
first cycle that ran once the machine woke up.

That module also names its own fallback: "if the machine dies for good, the
absence of the daily message is itself the alert." That is the part that does
not work. Nobody notices a Telegram message that did not arrive, and the failure
this is meant to catch — a Mac that rebooted into the FileVault unlock screen —
produces exactly that: nothing, indefinitely.

An alert cannot be sent from inside the outage, so something outside the Mac has
to be watching for silence. That is all this adds: proof of life sent while
things are fine, and a third party that shouts when it stops arriving.

## Scope

Absence only. Cycle failures already reach the operator through the existing
Telegram notifier, and duplicating them into a second channel would train the
operator to ignore both.

## Design

### `services/uptime_ping.py`

```python
class UptimePing:
    def __init__(self, base_url: str | None, slug: str, *, timeout_seconds: float = 10.0)
    def beat(self) -> None   # best-effort; never raises
```

An unset `base_url` makes `beat()` a no-op. Unconfigured is a supported state:
a checkout that has never heard of this feature must behave exactly as before.

### Where the secret lives

The ping URL carries a token, so it belongs in the `0600` `.env` as
`UPTIME_PING_BASE_URL`, typed `SecretStr` in `config.py` alongside
`telegram_bot_token` and the other secrets.

What reaches the LaunchAgent plist is only the per-route slug, passed as
`--ping-slug youtube-to-tiktok` next to the existing `--lock-path` arguments.
`manage_launch_agent.py` derives that slug from the last component of the
label, exactly as it already derives the two lock paths, rather than taking a
new install flag: a reinstall then keeps two routes on two checks without the
operator having to remember anything.
`docs/go-live.md` states that the plist holds only fixed executable paths and route
arguments while credentials stay in `.env`; writing a tokenised URL into the
plist would silently break that. Joining base and slug at runtime also matches
healthchecks.io's ping-key-plus-slug scheme, so two route checks come from one
secret.

### Per-route checks

Both LaunchAgents get their own check. A shared check stays green as long as
either supervisor is pinging, which hides the case this is supposed to catch:
one agent unloaded or wedged while the other keeps cycling.

### Validation

At construction: HTTPS only, no credentials in the URL, and no loopback,
private, or link-local host — the boundary `services/url_security.py` already
enforces for source URLs, minus its DNS resolution. This URL comes from the
operator's own `.env` rather than from a scraper, and a blocking lookup would
sit in supervisor startup. A URL that fails validation disables pinging instead
of raising, and prints one line naming the reason without the URL.

### Failure behaviour

`beat()` catches everything and is bounded by a 10-second timeout. This follows
the rule `uptime_heartbeat.py:128` already states: liveness reporting must never
be what stops a cycle from running. Errors print the exception class name only,
never the URL, matching `_notify` in `supervisor.py`.

### Wiring

One beat per supervisor loop iteration, next to `_report_heartbeat`, before the
cycle runs. With `--interval 900` that is a beat roughly every 15 minutes.

The monitor's grace period wants to be about an hour rather than fifteen
minutes: a cycle may legitimately run 20 minutes against
`REMOTION_RENDER_TIMEOUT_SECONDS=1200`, and the next beat only lands after it
returns.

`manage_launch_agent.py` gains `--ping-slug` so a reinstall writes it into the
plist.

## Tests

- No-op when `UPTIME_PING_BASE_URL` is unset.
- Rejects `http`, credential-bearing, and private-address URLs, and pinging is
  disabled rather than fatal when it does.
- Posts to base-plus-slug.
- Survives timeouts and connection errors without raising.
- Never emits the URL, on any path.
- Supervisor level: exactly one beat per loop iteration, and a pinger that
  raises internally does not stop the cycle.

## Operator setup, once

Create two checks on healthchecks.io's free tier, set each grace period to an
hour, point them at email or a Telegram integration, and put the ping key in
`.env` as `UPTIME_PING_BASE_URL`.

## Not in scope

Publishing run state or exit codes to the monitor. The operations dashboard
sidecar already covers local inspection, and this feature answers one question:
is the machine still cycling.
