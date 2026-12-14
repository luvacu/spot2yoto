# Spot2Yoto

Spot2Yoto discovers Spotify playlist links in Yoto Make Your Own card descriptions and offers a browser dashboard to preview and synchronize them. Multiple playlists are merged in description order, with duplicate tracks kept at their first occurrence. A worker runs requested and scheduled jobs. A separate web process serves the dashboard.

Spotify supplies playlist metadata. Audio is found separately using a YouTube search through yt-dlp and converted with FFmpeg. It is **not downloaded from Spotify**. Search results may be missing, unavailable or incorrect. Check that you have permission to obtain and use the audio, review results and listen to the card. The sync blocks incomplete sources and keeps a journal around card writes, but it cannot eliminate every concurrent edit or guarantee that a matched recording is correct.

**Release status.** The checked-in Compose file uses the development image `spot2yoto:local`. It is not a downloadable release. A release must supply a verified Docker Hub image reference with a version and multi-platform index digest. The browser smoke test has run on ARM64 Docker Desktop. Both native ARM64 and emulated amd64 runtime images passed offline non-root, read-only import and asset checks, including FFmpeg/ffprobe 7.1.6-0+deb13u1, Deno 2.9.9 and yt-dlp 2026.12.06. A Synology NAS, real provider accounts, physical playback, the release workflow and the exact release artifact have not been verified. See [release handoff](docs/release.md).

## Start the dashboard

You need Docker with Compose, a Yoto account with MYO cards, and Spotify and Yoto developer applications. For a released build, obtain the release's `docker-compose.yml` and checksum from its trusted release page and verify the checksum.

1. Place the Compose file in a private project folder. On a fresh installation, the first visitor who submits a valid passphrase twice at `/setup` becomes the sole administrator. Keep access private and complete setup before enabling a remote proxy. No claim file or Docker log code is needed.
2. For access on the Docker host, leave `PUBLIC_BASE_URL` as `http://127.0.0.1:8080` and the default loopback port binding. Start a downloaded release with your container manager or `docker compose up -d`. From a source checkout, run `docker compose up --build -d`. Open `http://127.0.0.1:8080` **on that host**. Opening `http://localhost:8080/` redirects to that canonical address. Use the canonical address for setup and provider callbacks. For a remote browser, use an SSH local forward with the same loopback origin. The browser's loopback address is its own machine.
3. Choose and confirm a nonempty password. You will be signed in and taken to **Home**. Once an administrator exists, setup is disabled. Upgrades preserve the existing administrator.
4. Open **Settings**, then **Connections**, and follow the setup steps for Spotify and Yoto. If you already have developer apps from the CLI, add the new callback URL shown for each provider and reuse its Client ID. Spot2Yoto uses PKCE, so it only needs the Client ID. Select **Save & connect Spotify** or **Save & connect Yoto**, then approve access on the provider's site. Spot2Yoto supports one connection per provider. If you previously connected multiple Yoto accounts, disconnect the extras to resume syncing.
5. In the Yoto app, add one or more canonical `https://open.spotify.com/playlist/<id>` links to a MYO card's description. In Spot2Yoto use **Preview** to inspect the proposed changes or **Sync now** to apply them. Inspect the run and listen to the resulting card. Enable automatic sync under **Schedule** in **Settings**. It starts paused and accepts intervals of 1–720 hours.

Preview shows the current and proposed card content. Manual and scheduled syncs replace the chapters of linked cards with the playlist tracks that pass preparation, including when chapters were edited directly in Yoto before the run. The worker logs skipped tracks and retries them on the next sync. A card update requires at least one prepared track. The worker checks for concurrent edits before publishing. If a write's response is lost, it checks the live card against the journal before allowing a fresh update.

## Remote access and Synology

The Compose file uses named volumes and can be imported as a project in a compatible Synology Container Manager installation once a verified release image is available. These instructions are not a claim that a particular DSM or NAS model has been tested. Create the private project using the NAS file manager and complete first setup privately before exposing a reverse proxy. Avoid deleting project volumes when removing or recreating a project.

For remote access, configure your own HTTPS reverse proxy and set `PUBLIC_BASE_URL` to its exact HTTPS origin, for example `https://music.example.net` with no path, trailing query or fragment. Set `TRUSTED_PROXY` to `true` only for a trusted proxy that overwrites incoming forwarded host, scheme and client-address headers. The application trusts one proxy hop. Configure the proxy to forward the expected host and scheme, suppress OAuth query strings in access logs, and protect the upstream port from direct access. The default published port is loopback-only. Change the host bind only if your proxy needs a reachable private address and firewall it appropriately. Register callbacks again if the origin changes.

Run SQLite and lock files on local storage with reliable POSIX locking, not SMB or NFS. Both services need the shared `data` and `credentials` volumes. `web-private` holds the persistent session key, and `cache` is disposable media storage used by the worker. They run as the same non-root identity. The web and worker processes both have access to provider credentials, so compromise of either is within the credential trust boundary. Keep the host, project files and volumes private.

## Operations and recovery

Use **Runs** to inspect card outcomes and events. A fresh worker heartbeat indicates that the process is responding, not that a sync succeeded. A queued run stays queued when the worker is offline. If credentials expire, reconnect under **Connections** in **Settings**. Check free disk space, container logs and provider permissions for repeated failures. Container Manager's log viewer or `docker compose logs web worker` are secondary diagnostics. Avoid sharing OAuth callback URLs, credentials or private card data.

Change the administrator password under **Security** in **Settings** using the current password. There is no password reset or recovery route, file or code. Previously issued recovery codes are no longer accepted. Keep the password in a password manager.

For a card restore, open its recorded card details, preview a retained version and approve the restore. Restore checks retained media and current card state. A later sync can replace the restored chapters with the current playlist tracks.

Runs is pruned after 30 days or beyond 500 completed runs, and individual event streams are bounded. Up to five confirmed recovery versions per card are retained for 30 days. Unresolved writes remain until reconciled. The worker's cache is disposable. Do not delete live database files or lock files while services are running. Container logs rotate by default. Storage caps and cache behavior should be checked on the actual host.

Before backup, pause the schedule and stop **both** services. Back up the `data`, `credentials` and `web-private` volumes together, and keep the backup encrypted and access-controlled. The cache can be excluded. To restore, keep writers stopped, restore those three volumes together into fresh volumes, deploy a compatible image with the schedule paused, check login and connections, and run a preview before resuming. Refresh tokens may have rotated since the backup. For rollback, preserve the failed state separately, restore a compatible pre-upgrade backup and the corresponding older pinned image, and reconcile unresolved remote writes. Rolling back a container alone cannot undo a card update. Never start an older binary against a newer database schema.

## Moving from the old CLI

Stop the old application and cron jobs first. Keep a backup of the old database, configuration and token files. For a fresh installation, create the administrator, configure each provider under **Connections** in **Settings**, and preview live cards before enabling the schedule. A recognized old database already in the active data volume is backed up and migrated at startup, with old rows preserved separately. Unrecognized or newer schemas fail closed. See [operator notes](docs/operations.md) for troubleshooting and recovery details.

## Development and validation

For local development, start Compose Watch from the checkout:

```sh
docker compose -f docker-compose.yml -f compose.dev.yml watch
```

Keep the command running while you edit. Changes in `src/`, the Dockerfile, or the Python dependency files rebuild the web and worker images and recreate their containers using the same project volumes. Refresh the dashboard after a rebuild to see UI changes.

Tests use an isolated Docker image and fake providers. Never mount household volumes or use real credentials in tests.

```sh
docker build --target test -t spot2yoto-test .
docker run --rm --network none spot2yoto-test
docker run --rm --network none spot2yoto-test ruff check --no-cache src tests
docker compose config --quiet
```

The browser smoke test uses disconnected fake credentials to check safe authentication failure. The separate offline journey test uses fake providers for a successful sync. The browser test needs a local runtime image, Python Playwright and its Chromium installation. See [developer guidance](CLAUDE.md). It exercises a local fake-provider journey, not physical playback or a NAS. See [security reporting](SECURITY.md) for vulnerability handling and [release handoff](docs/release.md) for remaining gates.
