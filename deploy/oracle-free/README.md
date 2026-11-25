# Oracle Always Free deployment

> Six Star shares the VM that already runs the tennis pipeline. Follow
> [`SIXSTAR_COTENANT.md`](SIXSTAR_COTENANT.md), not the cutover below, which is
> the tennis pipeline's history and starts with `bootstrap.sh`.

This deployment keeps the TikTok-to-YouTube route running on an Oracle Ampere
VM when the laptop is off. The installer never enables or starts the cloud
service, and a publisher-host record that travels with the state stops a
restored copy from publishing beside the original.

## 1. Create the VM

In Oracle Cloud, create an Always Free Ampere A1 compute instance with Ubuntu
24.04, at least 2 OCPUs and 12 GB RAM (the existing VM has 3 and 18 GB), and a
150 GB boot volume. Add only an SSH ingress rule, restricted to your current
public IP. Do not expose Ollama or any pipeline
port to the internet.

Keep the tenancy on pay-as-you-go only if you intentionally upgrade it. Oracle
may ask for a payment card for identity verification even when the selected
resources are Always Free. Capacity can be unavailable in some regions, and an
idle free instance can be reclaimed.

## 2. Upload the code and install dependencies

Clone the repository into the VM user's home directory, then run:

```bash
cd ~/AlcarazAttackPipeline
sudo ./deploy/oracle-free/bootstrap.sh
```

The bootstrap installs Python 3.11 (from the deadsnakes archive, because
Ubuntu 24.04 ships 3.12 and the project is tested on 3.11), Linux ARM64 Node 22,
Python dependencies, FFmpeg, Tesseract, Remotion's browser, Ollama, both
required local models, and 8 GB of swap. It refuses an existing `.venv` built on
another Python version. It does not copy secrets or start the pipeline.

Add `--with-impersonation` to also install `requirements-impersonation.txt`
(see step 3). `--skip-models` and `--swap-gb N` exist for the CI smoke test in
`.github/workflows/oracle-deploy-smoke.yml`; do not use them on the real VM.

Run `deploy/oracle-free/verify.sh` after the bootstrap and again after the state
is restored. It is read-only, prints one pass or fail line per check and exits
non-zero on any failure. It runs the production route preflight only once this
VM is the recorded publisher, because live preflight claims a missing record.
Pass a TikTok video URL as its only argument to also run one
`yt_dlp --simulate` probe, with `--impersonate chrome` when the setting is on;
without a URL it never contacts TikTok.

## 3. Check extraction from the VM

Before moving any state, confirm TikTok and YouTube metadata extraction works
from the Oracle datacenter IP; provider anti-bot behaviour is the main unproven
risk. Run the probe on the VM itself (metadata only, nothing downloaded):

```bash
.venv/bin/python probe_source_extraction.py --platform tiktok \
  --accounts example_creator_a example_creator_c example_creator_e
```

The CI smoke workflow runs the same probe from a GitHub-hosted runner, also a
datacenter IP. On 2026-10-11 plain TikTok requests failed for all three
profiles there and impersonated requests returned 25 entries each (see
`docs/field-notes.md`), so expect to need impersonation on the VM.

If TikTok refuses plain requests, install the optional impersonation backend and
opt in on the VM only:

```bash
.venv/bin/python -m pip install -r requirements-impersonation.txt
```

then set `TIKTOK_DOWNLOAD_IMPERSONATION_ENABLED=true` in the VM's `.env` (step
4). yt-dlp then sends `--impersonate chrome` on every TikTok request. With the
setting on and `curl_cffi` missing, preflight fails every TikTok cycle instead
of fetching without impersonation.

The file pins yt-dlp's own tested `curl_cffi` set and is kept out of
`requirements.txt` on purpose: yt-dlp's TikTok extractor already asks for
impersonation on some requests whenever `curl_cffi` is importable, so installing
it changes TikTok behaviour even with the setting off. Install it only together
with the setting.

## 4. Move private state safely

Order matters: stop the laptop, hand off, restore, claim, then start the VM.
Never run the laptop and cloud publishers together.

On the laptop, stop the live service, then hand off. The uninstall command
removes the LaunchAgent definition after stopping it, so save the deployed
command or plist first for rollback:

```bash
.venv/bin/python manage_launch_agent.py \
  --label com.alcarazattack.pipeline.tiktok-to-youtube uninstall
.venv/bin/python manage_publisher_host.py handoff
```

`handoff` refuses while any supervisor or pipeline still holds its lock under
`runs/`. Otherwise it rewrites `runs/publisher-host.json` as released, then
writes and verifies a fresh encrypted backup (same key and output options as
`backup_private_state.py create`) and prints its path. From then on the laptop
refuses to publish, even if its supervisor is restarted by mistake, and the
backup carries the released record to the VM. If the backup step fails, the
laptop stays released; re-run `handoff`.

Copy the new `.aapbackup` archive and its separate backup key to the VM using
`scp`. Never place the backup key in Git. On the VM, verify and extract into a
new staging directory (the extraction command creates it):

```bash
.venv/bin/python backup_private_state.py verify /path/to/state.aapbackup \
  --key-file /path/to/backup-key
.venv/bin/python backup_private_state.py extract /path/to/state.aapbackup \
  --key-file /path/to/backup-key --output-dir ~/pipeline-restore
rsync -a --exclude manifest.json ~/pipeline-restore/ ~/AlcarazAttackPipeline/
chmod 600 ~/AlcarazAttackPipeline/.env
```

Delete the transferred key and archive from the VM after restore. Keep the
original encrypted backup and key in separate trusted locations.

Edit the restored `.env` with the keys in `oracle.env.example`. At minimum set
`SOURCE_CREATOR_TEXT_OCR_ENGINE=tesseract`: the laptop's `macos_vision` cannot
run on Linux, and the pipeline refuses to analyse sources rather than read
"no OCR text" as "no watermark".

The laptop's `.env` also points `CLEAN_PLATE_PYTHON_BIN`,
`SOURCE_UPSCALE_PYTHON_BIN`, `VSR_PYTHON_BIN` and `VSR_REPO_DIR` at the Mac-only
`.venv-vsr` toolchain, which the bootstrap does not build. With
`VIDEO_INPAINTING_BACKEND=clean_plate_local`, any render that needs watermark
repair therefore fails closed on the VM (no repaired output is ever passed on);
renders that need no repair are unaffected. Building that toolchain on ARM is
separate work.

Then claim publishing for the VM:

```bash
cd ~/AlcarazAttackPipeline
.venv/bin/python manage_publisher_host.py status
.venv/bin/python manage_publisher_host.py claim
```

`status` should show `"status": "released"` from the laptop. `claim` succeeds
directly only on a released record. Anything else means the laptop was not
handed off, and `claim` refuses:

- a missing or unreadable record needs `claim --force`;
- a record the laptop still owns needs
  `claim --force --confirm-host <laptop hostname>`, repeating the hostname
  `status` printed, so the command states which machine you confirmed is
  stopped.

The right fix in both cases is to go back to the laptop and run `handoff`. Force
only when the laptop is unreachable and you are certain its supervisor is
stopped: a laptop that was never released keeps its own active record and will
still publish if it is started again.

## 5. Verify, then cut over

Install the unit. The installer refuses unless this VM is the recorded
publisher, then runs route preflight plus the watermark and queue canaries. It
writes and reloads the unit but neither enables nor starts it:

```bash
cd ~/AlcarazAttackPipeline
sudo ./deploy/oracle-free/install-service.sh
```

If verification succeeds and the laptop service is still stopped, enable and
start the cloud service:

```bash
sudo systemctl enable --now alcaraz-attack-pipeline.service
sudo systemctl --no-pager --full status alcaraz-attack-pipeline.service
sudo journalctl -u alcaraz-attack-pipeline.service -n 100 --no-pager
```

Reboot once and confirm the unit returns to `active (running)`. Keep the laptop
copy stopped.

### Weekly digest

The digest reads the publishing machine's ledgers, so once this VM publishes,
the laptop's copy reports stale numbers. Move it here: unload it on the laptop
first, or both machines send one each Monday.

```bash
[ "$(uname -s)" = "Darwin" ] || { echo "Wrong machine: laptop only"; exit 1; }
launchctl bootout "gui/$(id -u)/com.alcarazattack.digest.weekly"
```

Then on the VM:

```bash
[ "$(uname -s)" = "Linux" ] || { echo "Wrong machine: VM only"; exit 1; }
cd ~/AlcarazAttackPipeline
sudo ./deploy/oracle-free/install-digest-timer.sh
sudo systemctl enable --now alcaraz-weekly-digest.timer
systemctl list-timers alcaraz-weekly-digest.timer --no-pager
```

It fires Monday 09:00 Toronto time, the laptop's old slot.

## Publisher-host guard

Each live cycle checks `runs/publisher-host.json` in preflight, and the publish
node checks it again before any rights or provider call. Publishing is refused
when the record is missing, unreadable, released, or names another machine, or
when this machine's identity cannot be read. The identity is a digest of
`/etc/machine-id` on Linux or the IOPlatformUUID on macOS, never something
stored under `runs/`, so a restored backup cannot carry the laptop's identity.

A missing record is claimed for the current machine at supervisor start and in
live preflight. That is how an existing single-host install adopts the guard;
it is also why the record must travel in the backup (it does) and why the
installer refuses a VM that has not explicitly claimed.

`PUBLISHER_HOST_GUARD_OVERRIDE=true` lets a machine publish while the record
names another machine. It is audited as `publisher_host_guard_overridden` and
should stay off. It does not cover a missing or unreadable record.

The two machines share no live state, so the VM cannot see a laptop that was
never released. The tooling closes the ordinary paths to that state: `handoff`
is the documented way to take the cutover backup and always releases first,
the VM cannot claim an unreleased record without `--force` (and
`--confirm-host` naming the laptop), and the installer refuses a VM that has
not claimed. What remains is an operator deliberately forcing the claim while
the laptop can still start.

## Rollback

Stop and disable the cloud unit, run `manage_publisher_host.py handoff` on the
VM, restore that backup on the laptop, run `manage_publisher_host.py claim` on
the laptop, then reinstall the LaunchAgent.

### Encrypted state backup

The VM is the only copy of live state once it publishes. A daily timer writes
an authenticated, encrypted archive to `runs/backups/` at 13:30 Toronto. That
is after the posting window and well before the quiet hour, and it never
catches up inside a window. It then prunes verified archives (the newest 8
are kept, plus anything under 90 days old).

The key lives outside the project tree, at
`~/.config/alcaraz-attack-pipeline/private-backup.key`. Use the laptop's key,
so either machine can verify the other's archives. Laptop window:

```bash
[ "$(uname -s)" = Darwin ] || { echo "Run on the laptop"; exit 1; }
ssh ubuntu@<vm> 'install -d -m 0700 ~/.config/alcaraz-attack-pipeline' && scp ~/Library/"Application Support"/AlcarazAttackPipeline/private-backup.key ubuntu@<vm>:.config/alcaraz-attack-pipeline/private-backup.key && ssh ubuntu@<vm> 'chmod 0600 ~/.config/alcaraz-attack-pipeline/private-backup.key'
```

VM window, outside 23:00-12:00 Toronto:

```bash
[ "$(uname -s)" = Linux ] && [ "$(hostname)" = alcaraz-pipeline ] || { echo "Run on the VM"; exit 1; }
cd ~/AlcarazAttackPipeline && sudo ./deploy/oracle-free/install-backup-timer.sh && sudo systemctl start alcaraz-state-backup.service && journalctl -u alcaraz-state-backup.service -n 20 --no-pager && sudo systemctl enable --now alcaraz-state-backup.timer
```

Off-host copy: `deploy/oracle-free/pull-backups.sh ubuntu@<vm>` on the laptop
copies new archives to `~/AlcarazBackups/vm` and verifies the newest one.

## Claude API key on the VM

The VM keeps the Anthropic key as a systemd credential: a blob in
`/etc/credstore.encrypted/anthropic_api_key`, encrypted by `systemd-creds` with
this host's key (`/var/lib/systemd/credential.secret`, root-only; this shape has
no TPM). When `.env` selects a Claude provider, the installer renders the unit
with `LoadCredentialEncrypted=anthropic_api_key:...`, and systemd decrypts it
into the unit's `$CREDENTIALS_DIRECTORY` at start. The key is never in `.env`,
the environment, argv, a log, a backup or git; preflight refuses
`ANTHROPIC_API_KEY` in `.env` or the environment.

Store it, over SSH as `ubuntu` (prompts without echo; the key goes straight
into `systemd-creds` through a pipe):

```bash
systemd-ask-password -n "Anthropic API key:" | sudo systemd-creds encrypt --name=anthropic_api_key - /etc/credstore.encrypted/anthropic_api_key && sudo chmod 0600 /etc/credstore.encrypted/anthropic_api_key
```

`.venv/bin/python manage_anthropic_key.py set` prints the same command. Check it
without printing the key:

```bash
sudo .venv/bin/python manage_anthropic_key.py status
sudo deploy/oracle-free/run-with-anthropic-key.sh .venv/bin/python manage_anthropic_key.py status
```

The first shows whether the blob is root:root 0600 and whether the running unit
loads it; the second decrypts it in a throwaway unit and shows the last four
characters. `deploy/oracle-free/verify.sh` runs both checks once `.env` selects
Claude.

Anything interactive that needs the key (the vision replay, a manual check)
runs through the same wrapper, never by reading the blob in a shell:

```bash
sudo deploy/oracle-free/run-with-anthropic-key.sh .venv/bin/python replay_vision.py --audit-dir runs/.alcaraz-attack-pipeline-audit
```

Switching providers is an `.env` change (`LLM_PROVIDER=anthropic`,
`SOURCE_VISION_PROVIDER=anthropic`) followed by `sudo systemctl stop
alcaraz-attack-pipeline.service`, `sudo ./deploy/oracle-free/install-service.sh`
and `sudo systemctl start alcaraz-attack-pipeline.service`. The installer
refuses a Claude configuration while the blob is missing, drops
`Requires=ollama.service` only when nothing still uses Ollama, and leaves out the
CPU-tuned vision pins (900 s, 2 candidates) once vision runs on Claude. Ollama
stays installed. Rollback: set both providers back to `ollama`, reinstall the
unit the same way, then optionally `sudo rm` the blob.

`--with-hardening` adds `alcaraz-attack-pipeline.service.d/hardening.conf`
(`ProtectSystem=full` and kernel/cgroup protections). CI starts the unit with it
in mock mode, which does not render; run one real render with it before keeping
it.

Limits, stated plainly:

- The blob is bound to this VM's host key. A restored or rebuilt VM cannot
  decrypt it; enter the key again with the command above. Backups never carry
  it: `backup_private_state.py` collects only state files inside the project,
  `pull-backups.sh` copies only `*.aapbackup` archives, and
  `/var/lib/systemd/credential.secret` is outside both.
- The service runs as `ubuntu`, the account people and AI sessions SSH in as.
  systemd makes the decrypted credential readable by the unit's user (and
  root). It does this with an ACL for the unit's uid, so any other `ubuntu`
  process can open
  `/run/credentials/alcaraz-attack-pipeline.service/anthropic_api_key` while
  the unit runs (measured 2026-10-16, docs/field-notes.md). Anyone who can SSH
  in as `ubuntu`, including an AI session over SSH, can read the key, with or
  without sudo.
  `docs/vm-service-user-plan.md` describes the fix: a dedicated no-login
  service user.
- The backstops stay the same: a key used only by this pipeline, a Console
  workspace spend limit at or below $100, and rotation whenever the key may
  have been seen.
