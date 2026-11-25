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
   rsync -a /tmp/SixStarPipeline/ ubuntu@<server-ip>:SixStarPipeline/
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

## Not installed yet

The weekly digest, performance review and state backup timers still carry
tennis names and paths. Leave them off for Six Star until they are renamed;
the tennis ones keep running as before.
