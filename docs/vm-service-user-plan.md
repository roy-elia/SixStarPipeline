---
owner: roy-elia
status: needs-review
review_note: Copied from AlcarazAttackPipeline on 2026-11-23 and still describes the Alcaraz tennis project; do not rely on it for Six Star until the owner reviews it.
last_updated: 2026-11-24
source_of_truth: local
tags: []
---
# Plan: run the VM service as a dedicated no-login user

> Note: examples in this document come from the tennis version (AlcarazAttackPipeline) that Six Star was adapted from.

Status: plan only, not implemented (2026-10-16).

## Why

`alcaraz-attack-pipeline.service` runs as `ubuntu`, the account the operator
and AI sessions SSH in as. systemd makes a unit's decrypted credentials readable
by the unit's user through an ACL on a tmpfs in the host mount namespace, so
any `ubuntu` process can read the Anthropic key from
`/run/credentials/alcaraz-attack-pipeline.service/` while the service runs
(measured with a dummy credential on 2026-10-16, docs/field-notes.md). The same account also owns `.env`, OAuth tokens and the publisher
record.

A dedicated system user `alcaraz` with no login shell would own the state and
run the unit, so an `ubuntu` session could not read the credential, `.env` or
`runs/` without root.

## The precondition that decides whether this is worth doing

`ubuntu` has passwordless sudo on this VM: `sudo -l` lists `(ALL) NOPASSWD:
ALL` (checked 2026-10-16), and the 2026-10-14 journal shows non-interactive SSH
sessions running `sudo` without a TTY. While
that holds, any `ubuntu` session (human, script or AI) can `sudo -u alcaraz` or
`sudo cat` past the separation. So step 0 is to require a password for sudo
(remove `ubuntu`'s `NOPASSWD` entry, which cloud-init normally writes to
`/etc/sudoers.d/90-cloud-init-users`; the directory is root-only, so confirm
the file name as root),
keeping a console path to recovery in the Oracle web console first. Without
step 0, the separation only stops non-sudo mistakes.

## Layout after migration

| Path | Owner | Mode | Notes |
| --- | --- | --- | --- |
| `/srv/alcaraz-attack-pipeline` (code checkout) | `ubuntu` | 0755 | `git pull` stays an `ubuntu` action; the service only reads code |
| `.venv/`, `watermark/node_modules` | `ubuntu` | 0755 | rebuilt by bootstrap as `ubuntu` |
| `/var/lib/alcaraz-attack-pipeline/runs` (`runs/` symlink target) | `alcaraz` | 0700 | ledgers, audit, OAuth tokens, publisher record |
| `/var/lib/alcaraz-attack-pipeline/.env` | `alcaraz` | 0600 | read via `EnvironmentFile=`-free path: `config.py` reads `.env` from the working directory |
| `/var/lib/alcaraz-attack-pipeline/home` | `alcaraz` | 0700 | `HOME`: yt-dlp, Remotion and node caches, backup key under `.config` |
| `/var/tmp/alcaraz-attack-pipeline` | `alcaraz` | 0700 | `TMPDIR` |

`config.py` resolves `.env` and `runs/` against the working directory, so the
unit's `WorkingDirectory=` becomes `/var/lib/alcaraz-attack-pipeline`, which
holds `.env`, `runs/` and a symlink `code -> /srv/alcaraz-attack-pipeline`;
`ExecStart` points at `/srv/alcaraz-attack-pipeline/.venv/bin/python
/srv/.../supervisor.py`. Check every path the pipeline derives from its own
file location (`PROJECT_DIR` in `scheduler.py`, the Remotion project directory)
before relying on this; any that assume code and state share a root need a
setting first.

## Migration steps

1. Step 0 above, then confirm `sudo -n true` fails for `ubuntu`.
2. Stop the service: `sudo systemctl stop alcaraz-attack-pipeline.service`.
3. Take and verify an encrypted backup (`backup_private_state.py create`, then
   `verify`) and pull it to the laptop.
4. `sudo useradd --system --home-dir /var/lib/alcaraz-attack-pipeline/home
   --shell /usr/sbin/nologin alcaraz`.
5. Move `.env`, `runs/` and the backup key into `/var/lib/alcaraz-attack-pipeline`
   with `install -o alcaraz -m 0600` / `chown -R alcaraz:alcaraz`, keeping modes.
6. Move the checkout to `/srv/alcaraz-attack-pipeline`. Leaving it in
   `/home/ubuntu` would need `o+x` on `/home/ubuntu`, which is 0700 on this VM
   (checked 2026-10-16), and that would expose the rest of the home directory's
   names.
7. Teach `install-service.sh` a `--service-user alcaraz` option instead of
   `$SUDO_USER`, render `User=alcaraz`, `WorkingDirectory=` and `HOME` as above,
   and add `ProtectHome=yes` (the service no longer needs `/home`).
8. Reinstall the unit, run `verify.sh` as `alcaraz` (`sudo -u alcaraz`), start
   the service, watch one full cycle and one real render.
9. Re-encrypt nothing: the credential blob is bound to the host, not the user,
   and systemd hands it to whichever `User=` the unit names.
10. The backup and digest timers move to `User=alcaraz` the same way.

## Rollback

Stop the service, move `.env`, `runs/` and the backup key back to
`/home/ubuntu/AlcarazAttackPipeline` with `ubuntu` ownership, reinstall the unit
with the current installer (which renders `User=$SUDO_USER`), start, and
`verify.sh`. The publisher record and machine id do not change, so no handoff is
needed. Restore the `NOPASSWD` sudo entry only if step 0 itself caused a
problem.

## What it does not fix

Root on the VM can always read the key, and so can anyone with the Oracle
console. The backstops remain a dedicated key, a Console workspace spend limit
at or below $100, and rotation.
