---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Source scout measurer

> Note: examples in this document come from the tennis version (AlcarazAttackPipeline) that Six Star was adapted from.

`scout_measure.py` measures public TikTok profiles so source candidates can be ranked with numbers. It is metadata-only and report-only.

```bash
.venv/bin/python scout_measure.py --accounts example_creator_k example_creator_r --floors 5000 15000 50000
.venv/bin/python scout_measure.py --accounts-file handles.txt   # one handle per line, # comments allowed
```

- Probes one handle at a time (`--spacing-seconds`, default 20) through the pipeline's cached yt-dlp profile discovery. Handles with a `TIKTOK_ACCOUNT_SEC_UIDS` mapping avoid TikTok's anonymous-listing refusals; the report says whether one is configured.
- Reports clips seen, tennis clips, pre-edited-title clips, median and max views, newest upload age, median gap between uploads, and tennis clips at or above each view floor. No titles, URLs or media are written.
- Writes `runs/scout/measure-<timestamp>.json` (0600) and prints a table.
- Never reads or writes the source registry, rights ledger or approved-accounts list. A good measurement is not authorization: onboarding and grants stay with the owner.
- Limits: listing depth is whatever `TIKTOK_LOCAL_MAX_ITEMS` allows; burned-in text and broadcast footage are not detected here, only pre-edited title patterns.
