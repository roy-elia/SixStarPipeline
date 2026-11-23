# Metadata engine scheduling (review before installing)

Nothing here is installed or enabled. The files are examples to review.

Where each step can run. Claude calls (`analyze`, `smoke-test`, and the writer
inside the pipeline) read the Anthropic key through the pipeline's adapter: the
login Keychain on the Mac, the pipeline's systemd credential
(`/etc/credstore.encrypted/anthropic_api_key`) on the VM. See
`deploy/oracle-free/README.md` for storing it. Without it, `analyze` exits
non-zero with `key_unavailable` and the writer falls back to the optimizer's own
path. `collect`, `discover` and `report` need only the YouTube key and run
anywhere.

On the VM the key exists only inside a unit that loads the credential. The
pipeline unit does once `METADATA_WRITER_CLAUDE_ROUTES=tiktok_to_youtube` is set
and the unit is re-rendered by `install-service.sh`. The weekly unit here loads it itself. A
one-off command goes through main's wrapper:

```bash
sudo deploy/oracle-free/run-with-anthropic-key.sh .venv/bin/python -m metadata_engine smoke-test --live
```

- `weekly.sh` runs `collect` and, only if it succeeds, `analyze`. It must run
  from the project root, where `config/sources.yaml`, `.env` and `runs/` live.
- `alcaraz-metadata-engine.service.in` and `.timer` follow the same
  `@@PLACEHOLDER@@` convention as `deploy/oracle-free/`. Substitute the
  placeholders, copy both to `/etc/systemd/system/`, then:

  ```bash
  sudo systemctl daemon-reload
  sudo systemctl enable --now alcaraz-metadata-engine.timer
  ```

- `crontab.example` is the cron equivalent.

Quota: one weekly collect over 20 channels at 50 uploads each costs roughly
60-100 of the 10,000 daily units. Statistics for videos under 30 days old are
re-fetched on each collect, so a daily collect (same command, its own timer)
gives finer view-growth data at the same small cost; it is not set up here.

The playbook, the writer that reads it and the report's medians are guidance
derived from YouTube statistics. Until `YOUTUBE_DERIVED_METRICS_COMPLIANCE_ACCEPTED`
is true, `analyze` exits non-zero before any Claude call (so `weekly.sh` fails
after `collect`), the writer falls back with `derived_metrics_not_accepted`, and
`report` shows counts only.

`analyze` never changes the playbook the writer reads. It stages
`playbook.staged.md` and prints its sha256. Read it, then make it live with
`python -m metadata_engine approve-playbook --sha256 <digest>`; a staged file
that changed after it was printed is refused.

Run `collect` at least once before the first `analyze`. The analyst ignores
videos younger than seven days, but the first collect already brings in each
channel's last 50 uploads, most of which are older than that.
