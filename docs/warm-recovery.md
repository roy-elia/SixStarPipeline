---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Warm recovery kit

> Note: examples in this document come from the tennis version (AlcarazAttackPipeline) that Six Star was adapted from.

Keep the recovery kit off the pipeline Mac and test it quarterly. It consists of:

- the newest verified `.aapbackup` archive;
- the AES-GCM key stored separately from that archive;
- this repository at the deployed commit;
- the Python requirements files and `watermark/package-lock.json`;
- replacement Google and TikTok OAuth client credentials held outside Git;
- the LaunchAgent labels and account lists recorded in the operator password
  manager, not in the backup manifest.

The encrypted backup manifest records the Python, SQLite, operating-system, and
machine versions plus hashes of dependency manifests. SQLite files are captured
with the online backup API, checked during capture, authenticated by the archive,
and subjected to a full `integrity_check` during extraction. The manifest also
lists intentionally excluded media, caches, logs, and the encryption key.

Quarterly exercise:

```bash
.venv/bin/python backup_private_state.py drill /path/to/latest.aapbackup \
  --key-file /separate/path/private-backup.key
.venv/bin/python backup_private_state.py prune --output-dir /path/to/backups
.venv/bin/python diagnose.py
.venv/bin/python simulate_pipeline.py --local-llm
.venv/bin/python supervisor.py --dry-run -- --accounts example_creator_a
```

After a real machine loss, install the pinned runtimes, extract into a new private
directory, replace OAuth client credentials, reauthorize each platform, run
`youtube_data_lifecycle.py reconcile --apply`, and complete a private canary.
Do not copy a stale token vault onto a second simultaneously active machine.
Record the exercise date and archive name in the operator's private runbook.
