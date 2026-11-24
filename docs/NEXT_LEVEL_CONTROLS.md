---
owner: roy-elia
status: active
last_updated: 2026-11-23
source_of_truth: local
tags: []
---
# Next-level pipeline controls

These controls improve planning and recovery without widening publication,
rights, or analytics authority.

## Content portfolio and runway

`operations.py status` reports the licensed-edit inventory runway, the measured
seven-day discovery yield, expected weekly candidate supply, and the next
content lane. One operator-recorded original-analysis slot is reserved each
week. Low licensed runway switches the recommendation to that lane; it never
generates or substitutes a voice.

## Decision replay

Capture only bounded policy inputs—counts, blocker code, timestamp, and whether
the weekly original has shipped—then replay the current pure policy locally:

```bash
.venv/bin/python replay_decisions.py capture runs/replay/example.json \
  --captured-at 2026-09-25T12:00:00+00:00 --ready-items 1 \
  --healthy-sources 2 --blocker discovery_already_used \
  --discovery-total-runs 20 --discovery-successful-runs 4
.venv/bin/python replay_decisions.py replay runs/replay/example.json
```

Replay performs no network, render, message, or publish operation and stores no
source identifiers, URLs, titles, credentials, or correspondence.

## Rights workflow

`manage_rights_outreach.py correspondence` appends a timestamped incoming,
outgoing, or internal event. Evidence is stored outside SQLite; the ledger keeps
its reference and SHA-256. Active duplicate outreach is rejected. Expiring and
expired replies appear in operations alerts.

`review-permission` requires a reply, restrictions, a future expiry, and hashed
incoming evidence. It records the reviewer and emits a grant candidate, but it
does not write the immutable rights ledger. Creating a real grant remains a
separate explicit operator action.

## Experiment governance

Use `manage_creative_experiment.py register` to record the hypothesis, primary
metric, sample floor, guardrail, and stop rule. Assignment remains disabled
until `approve --approved-by ...` succeeds. Raw counts may collect after
approval, but derived metrics and a winner remain suppressed until Google
acceptance is configured.

## Wake recovery and fault injection

The first normal cycle after an outage is marked as the single catch-up cycle.
Missed daily windows are counted, but the supervisor never starts one cycle per
missed day and never bypasses normal budget, rights, review, or schedule gates.

Run the isolated resilience drill with:

```bash
.venv/bin/python resilience_drill.py
```

It covers expired OAuth, Telegram outage state, a full-disk write failure, a
killed render, corrupt backup, stale rights, and interrupted SQLite. All state
is created under a disposable temporary directory; no external calls occur.

## Typed route profile

`config/route-profiles/production.json` is the small operator-facing policy.
Validate it, inspect its compiled settings, and audit the larger environment:

```bash
.venv/bin/python manage_route_profile.py validate config/route-profiles/production.json
.venv/bin/python manage_route_profile.py effective config/route-profiles/production.json
.venv/bin/python manage_route_profile.py audit config/route-profiles/production.json
```

The audit reports unknown and deprecated environment keys, redundant profile
fields, and conservative candidates for unused settings. It never deletes a
setting automatically.
