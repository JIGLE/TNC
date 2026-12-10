# TNC: TrueNAS Scale Companion

Tells your chat channels when an app on your TrueNAS has an update. Starting with game servers
(RuneScape: Dragonwilds), with Docker image and GitHub release watches too.

Planned next: a web UI, more channels, and app icon repair. See the project plan in the issues.

## Install on TrueNAS
1. Apps > Discover Apps > Install via YAML. Name the app anything in lowercase, e.g. `companion`.
2. Paste [`deploy/compose.yaml`](deploy/compose.yaml) and install. There is nothing to edit.
3. Open the app's logs and copy the password from the line `UI on port 8787. Password: ...`.
4. Open `http://YOUR-NAS-IP:8787`, log in, go to **Channels** and add your Discord webhook (Save and send test).

The first start already watches the RuneScape: Dragonwilds server (Steam app 4019830). Until a channel is complete,
the page shows a banner saying what is missing, and the watcher waits instead of crashing.

- **Watches:** add other apps (Steam build, Docker image, GitHub release) and choose which channels each one tells.
- **Channels:** Discord, Telegram, ntfy, Slack, Email, or a generic webhook (for bridges to WhatsApp, Matrix, Home Assistant).
- **Settings:** check interval, when to warn about a failing check, default message.
- **Change the password:** add `TNC_PASSWORD` to the compose `environment`. Otherwise one is generated and kept in `/data/auth.json`.
- **Update the app:** pull the new image, or stop and start the app.
- **Port in use?** Change the left number in `ports:`.
- **Webhook from the app settings:** `DISCORD_WEBHOOK_URL`, if you set it in the compose `environment`, still works and overrides the Discord webhook in the file.
- **Headless:** set `TNC_UI=0` to run without the web page and edit `config.json` by hand.

The page uses plain HTTP and a password, so keep it on your home network. Do not expose the port to the internet.
Webhook URLs and tokens are never sent back to the browser: they show as `********` and stay saved unless you type a new value.

The image is `ghcr.io/jigle/tnc`. If TrueNAS cannot pull it, the package is probably private:
set it to public in the package's settings on GitHub, or add registry credentials in TrueNAS.

## Config
- `channels`: `discord`, `telegram`, `ntfy`, `slack`, `email`, or `webhook` (generic JSON POST). The UI edits this file for you.
- `watches`: one per app. `source` is `steam` (needs `app_id`), `image` (Docker Hub or ghcr.io, needs `image`) or `github` (needs `repo`).
- `config.json` is re-read on every check, so edits apply without a restart. A broken edit is ignored (the previous config keeps running) and logged. Delete `state.json` to start over from a fresh baseline.
- To edit it with the default volume: `docker exec -it tnc vi /data/config.json`. Or use a dataset, as above.
- Set `GITHUB_TOKEN` in the compose `environment` if GitHub rate-limits the release checks.

[`deploy/config.more-examples.json`](deploy/config.more-examples.json) shows the other channel and source types.

## App icons (optional)
TrueNAS shows a default icon for custom apps, and resets icons you add by hand. The **Icons** page sets an icon for any app and puts it back if TrueNAS removes it (for example after you delete and reinstall an app).

It is off until you give Companion access to TrueNAS's app storage. Edit the app and add this line under `volumes:`:
```yaml
      - /mnt/.ix-apps:/ixapps
```
Then open **Icons** and pick an app. Either enter the address you open the app at (for example `http://192.168.1.10:8096`) and click **Find icon** to use the icon its web page already declares, or paste a link to an image. Save, then reload the TrueNAS Apps page.

By default a found icon is embedded in TrueNAS's metadata (up to 100 KB), so it still shows when the app is stopped. Untick the box to store a link to the app's own icon instead. Use the app's LAN address, not `localhost`, because Companion runs in its own container.

What it does: it adds one `icon:` line to each app's `metadata.yaml` and to the combined `/mnt/.ix-apps/metadata.yaml` that the Apps page reads, and re-checks once a minute. Before changing a file it saves a copy in `/data/icon-backups` (the last 10 per app). This is the only feature that edits TrueNAS's own files and it is not an official TrueNAS feature, so it may stop working after a TrueNAS upgrade. To undo everything, remove the volume line and click **Remove icon**, or copy a backup back.

## Which build is actually running (optional)
Steam shows the newest build, not the one your server has installed. To compare them, give Companion read-only access to the game server's folder: add a line under `volumes:`, for example
```yaml
      - /mnt/yourpool/apps/dragonwilds:/server:ro
```
then on the Steam watch set **Running-build file** (`manifest_path`) to the server's Steam appmanifest, e.g. `/server/steamapps/appmanifest_4019830.acf`. Find it with `find /mnt/yourpool/apps/dragonwilds -name "appmanifest_*.acf"`. Update messages then end with `running build X (restart to update)`, and one more message says when the server is running the latest build. `{running}` places it in a custom message. If the file cannot be read, the part is left out.

## Restart the game server automatically (optional)
Companion can restart a TrueNAS app when its Steam build changes. The image downloads the new game build on start, so the restart is what applies the update.
1. In TrueNAS, create a user that can only manage apps (Credentials > Local Users, role *Apps Write*), then an API key for that user (the user menu > API Keys).
2. In Companion, **Settings > TrueNAS**: enter the TrueNAS address (for example `https://192.168.1.10`) and the API key, save, and click **Test saved connection**. (`TRUENAS_URL` and `TRUENAS_API_KEY` in the compose `environment` also work.)
3. On the Steam watch, set **Restart this TrueNAS app** to the app's name in TrueNAS, and the wait in minutes (default 15).

The update message then says it will restart, and Companion posts again when it does. Safety rules: it waits the delay after the update, restarts **once per build** (a failed restart is reported, never retried in a loop), and skips the restart if the running build (see above) already matches. It redeploys the app, so anyone connected is disconnected. If you set a running-build file, a final message confirms the server is on the new build.

## Safety nets
- A source that fails 3 times in a row (`alert_after_failures`) sends an alert, then a "recovered" message. The watcher never goes silent.
- If every channel on a watch is down during an update, it retries on the next check.
- A broken channel never blocks the others.

## Develop
```bash
python -m unittest discover -s tests -v
```
This repository uses SHA-256 git hashes, so the workflow clones with plain `git` instead of `actions/checkout`, which cannot fetch them.
Pushes to `main` build and publish the image through GitHub Actions. Pull requests run the tests and a build without publishing.

## Notes
- Keep `config.json` private. It holds webhook URLs and tokens, and is git-ignored.
- Steam has no game version, so the default update message reads "<server> has updated", then the title and link of the game's latest Steam news post (usually the patch notes) with one or two summary lines, and the server build change in small print. It is built in for Dragonwilds; for another game set `news_app_id` on the watch. A custom message can place the notes with `{notes}`; without it they are appended. If the lookup fails the message is just the first line and the build change.
- The Steam build ID changes when the developer publishes, which can be before your container has restarted onto it.
