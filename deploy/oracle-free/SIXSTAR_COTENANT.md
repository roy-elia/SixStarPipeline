# Running Six Star beside the tennis pipeline

Six Star runs on the same Oracle VM as `alcaraz-attack-pipeline.service`, as a
second, smaller service: `sixstar-pipeline.service`. Nothing in these steps
stops, restarts, edits or reinstalls the tennis service. The tennis cutover
runbook in `README.md` does not apply here; do not run `bootstrap.sh` on this VM.

What keeps the two apart:

- Separate checkout (`~/SixStarPipeline`), so `.env`, `runs/`, rights ledger,
  spend ledger, YouTube token and Telegram lock are all its own.
- Its own Telegram bot. Two services polling one bot steal each other's updates.
- Renders take turns: `REMOTION_RENDER_LOCK_PATH` points at the tennis
  checkout's render lock, and the installer refuses any other value.
- Lower priority: `CPUWeight=20`, `IOWeight=20`, `Nice=10` against tennis's
  default 100, `MemoryMax=4G`, one Chromium worker.
- Posting window 14:00 to 23:00 Toronto, one post a day.
- The first YouTube upload is private (`PUBLISHER_REQUIRE_PRIVATE_FIRST_POST`
  stays at its default, true).

Rollback at any point: `sudo systemctl disable --now sixstar-pipeline.service`.
Tennis is unaffected either way.

## Before touching the VM (owner)

1. Rebrand the old YouTube channel to Six Star (name, handle, avatar and banner
   from the project files). Note its channel id, which starts with `UC`, from
   youtube.com/account_advanced while signed in to that channel.
2. If the Google OAuth consent screen the tennis client uses is in Testing,
   add the Google account that owns the Six Star channel as a test user.
3. In Telegram, create a new bot with @BotFather and keep its token. Send it
   `/start` so it can message you.
4. Merge the Six Star PRs so `main` holds the GTA pipeline.

## On the VM

All commands run as `ubuntu`. Check tennis is not mid-render first:
`pgrep -f renderEdit.mjs` should print nothing.

1. Copy the code. The repository is private, so clone it on the Mac and copy it
   over:

   ```bash
   # On the Mac
   git clone https://github.com/roy-elia/SixStarPipeline.git /tmp/SixStarPipeline
   rsync -a --exclude .env --exclude runs/ /tmp/SixStarPipeline/ ubuntu@<server-ip>:SixStarPipeline/
   ```

2. Build the checkout, using what tennis already installed (no sudo):

   ```bash
   cd ~/SixStarPipeline && deploy/oracle-free/setup-cotenant.sh
   ```

3. Write `.env` from the template, then add the secrets by hand. The client
   id, client secret and Telegram user id are copied file to file from the
   tennis `.env` so they are never printed:

   ```bash
   cp deploy/oracle-free/sixstar.env.example .env && chmod 600 .env
   grep -E '^(YOUTUBE_CLIENT_ID|YOUTUBE_CLIENT_SECRET|TELEGRAM_ALLOWED_USER_IDS)=' \
     ~/AlcarazAttackPipeline/.env >> .env
   nano .env   # add TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, YOUTUBE_EXPECTED_CHANNEL_ID
   ```

   TikTok fetches from this VM use whatever impersonation setting tennis uses.
   Copy it, and install `curl_cffi` when it is on:

   ```bash
   grep -E '^TIKTOK_DOWNLOAD_IMPERSONATION_ENABLED=' ~/AlcarazAttackPipeline/.env >> .env
   if grep -q '^TIKTOK_DOWNLOAD_IMPERSONATION_ENABLED=true' .env; then
     .venv/bin/python -m pip install -r requirements-impersonation.txt
   fi
   ```

4. Record the three creators' grants (commercial use deliberately not granted)
   and register them as sources:

   ```bash
   for h in example_creator_v example_creator_w example_creator_x; do
     .venv/bin/python manage_rights.py add --source-account "$h" \
       --source-platform tiktok --destination-platform youtube_shorts \
       --licensor "@$h account owner" \
       --evidence-reference "Owner statement 2026-11-22, written copies held privately by the owner" \
       --valid-from 2026-11-23T04:15:00Z --valid-until 2027-11-23T04:15:00Z \
       --territory worldwide --derivative-edits-allowed --watermark-removal-allowed \
       --audio-cleared --graphics-cleared \
     && .venv/bin/python manage_sources.py add "$h" --source tiktok --destination youtube_shorts
   done
   ```

5. Authorize the Six Star channel. From the Mac, open a tunnel for the OAuth
   callback, then on the VM print the sign-in link and open it on the Mac.
   Sign in as the Six Star account and pick the Six Star channel:

   ```bash
   # On the Mac, in its own window
   ssh -L 3456:localhost:3456 ubuntu@<server-ip>
   # In that session, on the VM
   cd ~/SixStarPipeline && .venv/bin/python authorize_youtube.py --no-browser
   ```

6. Make this VM the Six Star publisher. `--force` is needed once because no
   Six Star record exists anywhere yet:

   ```bash
   .venv/bin/python manage_publisher_host.py claim --force
   ```

7. Preflight with the real settings. It discovers nothing, renders nothing and
   posts nothing:

   ```bash
   sudo deploy/oracle-free/run-with-anthropic-key.sh .venv/bin/python run_pipeline.py \
     --route tiktok_to_youtube --discovery-mode profiles \
     --accounts example_creator_v example_creator_w example_creator_x --preflight-only
   ```

8. Install the unit. The installer refuses the tennis checkout and a private
   render lock, verifies, and does not start anything:

   ```bash
   sudo deploy/oracle-free/install-service.sh
   ```

9. Start it and watch both services:

   ```bash
   sudo systemctl enable --now sixstar-pipeline.service
   journalctl -u sixstar-pipeline.service -f
   systemctl status alcaraz-attack-pipeline.service
   ```

The first candidate arrives in the new Telegram bot for approval, as with
tennis. Run `deploy/oracle-free/verify.sh` from `~/SixStarPipeline` for a
read-only health pass.

## Tennis features on Six Star

Six Star runs the same features tennis has switched on, except the ones that
need tennis-only sources or a TikTok destination (see below). A `.env` written
from the template since this section was added already has the switches; an
older one gets them with step 10.

10. Add the switches, copy tennis's tuning values file to file (nothing is
    printed), and restart:

    ```bash
    cd ~/SixStarPipeline
    sed -n '/^# Features tennis runs/,/^OPERATIONS_DASHBOARD_PORT=/p' \
      deploy/oracle-free/sixstar.env.example | grep -v '^#' >> .env
    grep -E '^(TELEGRAM_APPROVAL_TIMEOUT_SECONDS|CANDIDATE_QUEUE_RETENTION_DAYS|RENDER_MAX_ATTEMPTS|RENDER_MAX_SOURCE_FAILOVERS|REMOTION_RENDER_TIMEOUT_SECONDS|SUPERVISOR_NO_CANDIDATE_MAX_BACKOFF_SECONDS|SOURCE_REGISTRY_[A-Z_]+_SECONDS|SOURCE_REGISTRY_STARVATION_PROBE_LIMIT|SOURCE_SEGMENT_[A-Z_]+|SOURCE_WATERMARK_SCAN_CACHE_TTL_SECONDS|YOUTUBE_OAUTH_HEALTH_[A-Z_]+_TTL_SECONDS|TIKTOK_LOCAL_CACHE_TTL_SECONDS|TIKTOK_LOCAL_PROFILE_ATTEMPTS|PUBLISHER_MAX_VIDEO_BYTES|AUDIT_STALE_RUN_GRACE_SECONDS|YTDLP_FORMAT|UPTIME_PING_BASE_URL)=' \
      ~/AlcarazAttackPipeline/.env | grep -v '^SOURCE_SEGMENT_MINING_ENABLED=' >> .env
    sudo deploy/oracle-free/run-with-anthropic-key.sh .venv/bin/python run_pipeline.py \
      --route tiktok_to_youtube --discovery-mode profiles \
      --accounts example_creator_v example_creator_w example_creator_x --preflight-only
    sudo systemctl restart sixstar-pipeline.service
    ```

11. Install the three timers. Each installer writes only `sixstar-*` units and
    never enables anything:

    ```bash
    sudo deploy/oracle-free/install-digest-timer.sh
    sudo deploy/oracle-free/install-performance-review-timer.sh
    sudo deploy/oracle-free/install-backup-timer.sh
    sudo systemctl enable --now sixstar-weekly-digest.timer \
      sixstar-performance-review.timer sixstar-state-backup.timer
    systemctl list-timers --all --no-pager | grep -E 'sixstar|alcaraz'
    ```

    Slots: review Monday 08:45, digest Monday 09:15 (both after tennis's),
    backup daily 12:30 Toronto. The backup uses the tennis backup key, so the
    copy the owner keeps off the VM opens both. Pull archives to the Mac with
    `deploy/oracle-free/pull-backups.sh ubuntu@<server-ip>` from a Six Star
    clone; they land in `~/SixStarBackups/vm`.

The dashboard listens on 127.0.0.1:8788 (tennis keeps 8787). Reach it with
`ssh -L 8788:localhost:8788 ubuntu@<server-ip>`.

## Not carried over

- YouTube search, clean-source substitution, same-moment matching and the
  official-alternative lookup: they find sources on YouTube, and no YouTube
  account has granted Six Star anything. Sources stay the three creators.
- TikTok publishing: Six Star has no TikTok account, and its sources are
  TikTok already.
- Watermark clean-plate removal (VSR): cleanup is off for every account,
  tennis included.
- The `analysis-edit-v1` creative experiment and the tournament calendar:
  both are tennis formats.
- Local Ollama vision: tennis's vision prompts judge tennis points, and a
  second model on the three shared cores would slow tennis renders. In its
  place `GTA_CLIP_CHECK_ENABLED=true` shows Claude frames of each source
  before it is accepted and rejects GTA 5 or older footage, face-cam
  commentary, and clips where nothing happens. Clips the owner rejects that
  it should have caught go into `NEGATIVE_EXAMPLES` in
  `services/gta_clip_check.py`.
- Competitor intelligence: needs a list of GTA channels to follow
  (`COMPETITOR_INTELLIGENCE_CHANNELS`) before it is switched on.
