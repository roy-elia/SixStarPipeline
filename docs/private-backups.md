---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Private State Backups

> Note: examples in this document come from the tennis version (AlcarazAttackPipeline) that Six Star was adapted from.

The repository excludes runtime state and credentials from Git. Use
`backup_private_state.py` to create an authenticated, encrypted snapshot of:

- `.env`
- OAuth refresh tokens
- rights, publishing, review, budget, and performance ledgers
- LangGraph checkpoint databases

The archive uses AES-256-GCM. Any modification or incorrect key causes
verification to fail.

## Keep the key and the archives apart

The defaults keep the key outside the project tree:

- key: `~/Library/Application Support/AlcarazAttackPipeline/private-backup.key`
- archives: `runs/backups/`

The separate default prevents a whole-project copy from carrying the ciphertext
and the key together. It does not protect against loss of the entire Mac. Keep a
second copy of the key in a password manager or on a separate trusted volume.

`backup_private_state.py create` still detects a colocated override and prints
`{"warning": "backup_key_stored_with_archives", ...}` to stderr whenever the key
and the output directory share the project root. That warning is not noise.

Keep them apart — put the key on a different volume from the archives:

```bash
.venv/bin/python backup_private_state.py init-key \
  --key-file /Volumes/keyvault/alcaraz/private-backup.key

.venv/bin/python backup_private_state.py create \
  --key-file /Volumes/keyvault/alcaraz/private-backup.key \
  --output-dir runs/backups
```

`verify` and `extract` take the same `--key-file`. Store a second copy of the key
in a password manager: if the only copy lives on the machine being backed up, the
backups are worthless in exactly the scenario they exist for.

### macOS: exclude the key from Time Machine

Time Machine backs up the project directory by default, which is precisely what
puts the key next to the ciphertext inside one restorable snapshot. Exclude the
secrets directory:

```bash
sudo tmutil addexclusion "$HOME/Library/Application Support/AlcarazAttackPipeline"
tmutil isexcluded "$HOME/Library/Application Support/AlcarazAttackPipeline"
```

The second command should report `[Excluded]`. Do this **after** a password
manager holds a copy of the key — once excluded, Time Machine will not restore it.

## Create the key once

```bash
.venv/bin/python backup_private_state.py init-key
```

The default key is
`~/Library/Application Support/AlcarazAttackPipeline/private-backup.key`, with
mode `0600`.

## Create and verify a backup

```bash
.venv/bin/python backup_private_state.py create
.venv/bin/python backup_private_state.py verify runs/backups/<archive>.aapbackup
```

Successful `create`, `verify`, `extract`, and `drill` commands write a private
`runs/backups/.last_verified.json` receipt containing the archive name,
verification time, action and manifest creation time. `operations.py status`
uses that receipt and the newest archive timestamp to report backup age; it
alerts after seven days or when no verified backup exists. The receipt is an
operational freshness signal, not a substitute for keeping the encryption key
on a different device or password manager.

Backups default to `runs/backups/` and are excluded from Git. Copy only the
encrypted `.aapbackup` file to a separate trusted storage location after
creation — not the surrounding `runs/` directory.

## What consistency the archive gives you

The manifest records `"consistency": "per_file"`, and that is the honest limit.

Each SQLite database is snapshotted through SQLite's own backup API and must pass
`PRAGMA quick_check`, so no individual database is captured torn or mid-write.
Each manifest entry records that integrity result, and extraction runs a full
`PRAGMA integrity_check` against every restored SQLite file before accepting the
restore. The manifest also records Python, SQLite, operating-system, and machine
versions; dependency-manifest hashes; and the classes intentionally excluded
from the archive.
But the files are captured one after another, not under a single global lock. A
backup taken while the pipeline is running can hold a publish ledger from one
instant and a candidate queue from a slightly later one: each file internally
valid, the set not a single point in time.

That matters when restoring state that cross-references other state — a candidate
can appear queued in one ledger and already published in another. For a snapshot
you can reason about across files, stop the supervisor first and back up while no
run is in flight.

## Inspect a recovery safely

Extraction never overwrites live state. It requires a new output directory:

```bash
.venv/bin/python backup_private_state.py extract \
  runs/backups/<archive>.aapbackup \
  --output-dir /tmp/alcaraz-state-restore
```

Stop the supervisor before manually restoring databases. Verify the extracted
manifest and replace live files deliberately rather than copying the whole
directory over a running pipeline. Complete the quarterly exercise in
[`warm-recovery.md`](warm-recovery.md) before relying on a new machine or backup
location.

## Drill and retention cleanup

The drill command authenticates the latest archive, restores it into a
disposable private directory, runs full SQLite integrity checks, validates the
restored file count, removes the disposable copy, and records a receipt:

```bash
.venv/bin/python backup_private_state.py drill
```

Retention cleanup is preview-only unless `--apply` is present. It always keeps
the newest eight archives by default, only selects older copies after 90 days,
and authenticates every candidate immediately before deletion:

```bash
.venv/bin/python backup_private_state.py prune
.venv/bin/python backup_private_state.py prune --apply
```
