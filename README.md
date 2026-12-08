# TNC: TrueNAS Scale Companion

Tells your chat channels when an app on your TrueNAS has an update. Starting with game servers
(RuneScape: Dragonwilds), with Docker image and GitHub release watches too.

Planned next: a web UI, more channels, and app icon repair. See the project plan in the issues.

## Install on TrueNAS
1. Apps > Discover Apps > Install via YAML. Name the app `tnc` (lowercase).
2. Paste [`deploy/compose.yaml`](deploy/compose.yaml) and replace `PASTE_YOUR_WEBHOOK_URL_HERE` with your Discord webhook URL.
3. Install. The app creates its own config and starts watching the Dragonwilds server.

Check the app's logs: you should see `watching 1 app(s)` and then `dragonwilds-server: baseline <build>`.
The first run sends nothing. A changed build after that sends a Discord message.

To send a test message right away, open a shell in the app and run `python -m tnc.watcher --test`.

- **Change the webhook later:** edit `DISCORD_WEBHOOK_URL` in the app settings. It wins over the file.
- **Update the app:** pull the new image, or stop and start the app.
- **No webhook yet?** The app waits and logs what is missing instead of crashing.
- **Keep the config in a dataset** you can edit from the TrueNAS file browser: swap the volume line as described at the bottom of the compose file.

The image is `ghcr.io/jigle/tnc`. If TrueNAS cannot pull it, the package is probably private:
set it to public in the package's settings on GitHub, or add registry credentials in TrueNAS.

## Config
- `channels`: `discord`, `telegram`, `ntfy`, or `webhook` (generic JSON POST, for bridges to WhatsApp, Matrix, Home Assistant).
- `watches`: one per app. `source` is `steam` (needs `app_id`), `image` (Docker Hub or ghcr.io, needs `image`) or `github` (needs `repo`).
- `config.json` is re-read on every check, so edits apply without a restart. A broken edit is ignored (the previous config keeps running) and logged. Delete `state.json` to start over from a fresh baseline.
- To edit it with the default volume: `docker exec -it tnc vi /data/config.json`. Or use a dataset, as above.
- Set `GITHUB_TOKEN` in the compose `environment` if GitHub rate-limits the release checks.

[`deploy/config.more-examples.json`](deploy/config.more-examples.json) shows the other channel and source types.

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
- The Steam build ID changes when the developer publishes, which can be before your container has restarted onto it.
