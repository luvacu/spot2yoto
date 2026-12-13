# Spot2Yoto

Spot2Yoto discovers Spotify playlist links in Yoto Make Your Own card descriptions and offers a browser dashboard to preview and synchronize them. Multiple playlists are merged in description order, with duplicate tracks kept at their first occurrence. A worker runs requested and scheduled jobs. A separate web process serves the dashboard.

Spotify supplies playlist metadata. Audio is found separately using a YouTube search through yt-dlp and converted with FFmpeg. It is **not downloaded from Spotify**. Search results may be missing, unavailable or incorrect. Check that you have permission to obtain and use the audio, review results and listen to the card. The sync blocks incomplete sources and keeps a journal around card writes, but it cannot eliminate every concurrent edit or guarantee that a matched recording is correct.

**Release status.** the checked-in Compose file uses the development image `spot2yoto:local`. It is not a downloadable release. A release must supply a verified Docker Hub image reference with a version and multi-platform index digest. The browser smoke test has run on ARM64 Docker Desktop. Both native ARM64 and emulated amd64 runtime images passed offline non-root, read-only import and asset checks, including FFmpeg/ffprobe 7.1.6-0+deb13u1, Deno 2.9.9 and yt-dlp 2026.12.06. A Synology NAS, real provider accounts, physical playback, the release workflow and the exact release artifact have not been verified. See [release handoff](docs/release.md).

## Start the dashboard

You need Docker with Compose, a Yoto account with MYO cards, and Spotify and Yoto developer applications. For a released build, obtain the release's `docker-compose.yml` and checksum from its trusted release page and verify the checksum. For local development, build the image from this checkout:

```sh
docker build --target runtime -t spot2yoto:local .
```

1. Place the Compose file in a private project folder. Beside it create a `setup` directory and a file named `claim.txt`. Put a unique random base64url code representing at least 32 random bytes in the file. A password manager can generate one. Do not use a sample or reuse a recovery code. The web container runs as UID/GID `10001:10001`. Grant that identity read and directory traversal access without making the code public.
2. For access on the Docker host, leave `PUBLIC_BASE_URL` as `http://127.0.0.1:8080` and the default loopback port binding. Start the project with your container manager or `docker compose up -d`. Open `http://127.0.0.1:8080` **on that host**. Opening `http://localhost:8080/` redirects to that canonical address. Use the canonical address for setup and provider callbacks. For a remote browser, use an SSH local forward with the same loopback origin or configure the HTTPS proxy below. The browser's loopback address is its own machine.
3. Enter the setup code and choose a passphrase of at least 14 characters. Save the one-time recovery code in a password manager. Remove `setup/claim.txt` after successful setup. If setup is locked, check that the file is a regular readable file with a valid code and that no administrator has already been created.
4. Open **Connections**, enter the public Spotify and Yoto client IDs and register the exact callback URIs shown there in the corresponding developer applications. Connect each account through the provider consent screen. Changing a client ID requires reconnection. Keep client secrets and provider tokens out of Compose and screenshots.
5. In the Yoto app, add one or more canonical `https://open.spotify.com/playlist/<id>` links to a MYO card's description. In Spot2Yoto select **Preview**, inspect the recorded card and proposed changes, then use **Sync now** or apply an explicitly reviewed change. Inspect the run and listen to the resulting card. Enable the schedule only after a satisfactory preview and sync. It starts paused and accepts intervals of 1–720 hours.

A preview does not publish card content. A first replacement of nonempty unverified content, a substantial removal, an unexpected remote edit, or a retained restore can require a fresh review. Reviews expire, and changes made after preview can invalidate them. If a write's response is lost, the worker compares the card with the journal before allowing another write. Review blocked or uncertain results in Runs rather than repeatedly submitting syncs.

## Remote access and Synology

The Compose file uses named volumes and can be imported as a project in a compatible Synology Container Manager installation once a verified release image is available. These instructions are not a claim that a particular DSM or NAS model has been tested. Create the private project and setup folder using the NAS file manager and arrange the UID/GID access above. Avoid deleting project volumes when removing or recreating a project.

For remote access, configure your own HTTPS reverse proxy and set `PUBLIC_BASE_URL` to its exact HTTPS origin, for example `https://music.example.net` with no path, trailing query or fragment. Set `TRUSTED_PROXY` to `true` only for a trusted proxy that overwrites incoming forwarded host, scheme and client-address headers. The application trusts one proxy hop. Configure the proxy to forward the expected host and scheme, suppress OAuth query strings in access logs, and protect the upstream port from direct access. The default published port is loopback-only. Change the host bind only if your proxy needs a reachable private address and firewall it appropriately. Register callbacks again if the origin changes.

Run SQLite and lock files on local storage with reliable POSIX locking, not SMB or NFS. Both services need the shared `data` and `credentials` volumes. `web-private` holds the persistent session key, and `cache` is disposable media storage used by the worker. They run as the same non-root identity. The web and worker processes both have access to provider credentials, so compromise of either is within the credential trust boundary. Keep the host, project files and volumes private.

## Operations and recovery

Use **Runs** to inspect card outcomes and events. A fresh worker heartbeat indicates that the process is responding, not that a sync succeeded. A queued run stays queued when the worker is offline. If credentials expire, use **Connections** to reconnect. Failures in one Yoto account do not necessarily prevent another from finishing. Check free disk space, container logs and provider permissions for repeated failures. Container Manager's log viewer or `docker compose logs web worker` are secondary diagnostics. Avoid sharing OAuth callback URLs, credentials or private card data.

If a password is lost, use the saved recovery code on the recovery page. If both are lost, create a new private `setup/recover.txt` with a fresh random base64url code of at least 32 bytes, enter it on that page with a new passphrase, save the new recovery code and remove the file. The original claim code cannot be reused. Password recovery invalidates sessions and pending OAuth attempts.

For a card restore, open its recorded card details, preview a retained version and apply its review. Restore checks retained media and current card state. It cannot guarantee recovery if upstream media no longer exists. A restored card is held for review before a later sync can replace it. A remote write may already have succeeded even when its response was lost. Resolve its journal state in the dashboard before retrying.

Runs is pruned after 30 days or beyond 500 completed runs, and individual event streams are bounded. Up to five confirmed recovery versions per card are retained for 30 days. Unresolved writes remain until reconciled. The worker's cache is disposable. Do not delete live database files or lock files while services are running. Container logs rotate by default. Storage caps and cache behavior should be checked on the actual host.

Before backup, pause the schedule and stop **both** services. Back up the `data`, `credentials` and `web-private` volumes together, and keep the backup encrypted and access-controlled. The cache can be excluded. To restore, keep writers stopped, restore those three volumes together into fresh volumes, deploy a compatible image with the schedule paused, check login and connections, and run a preview before resuming. Refresh tokens may have rotated since the backup. For rollback, preserve the failed state separately, restore a compatible pre-upgrade backup and the corresponding older pinned image, and reconcile unresolved remote writes. Rolling back a container alone cannot undo a card update. Never start an older binary against a newer database schema.

## Moving from the old CLI

Stop the old application and cron jobs first. Back up the old database, configuration and token files without printing secrets. The new application has no operator CLI. For a fresh installation, claim the administrator first, leave the schedule paused and mount a **stopped, consistent copy** at the optional `./legacy:/legacy:ro` entry in Compose. The importer accepts the fixed filenames `config.yaml`, `state.db`, `tokens.json`, `.spotify_cache`, and `tokens/*.json` in that directory. It rejects a database with SQLite sidecars or an unsupported schema. Files must be owned by root or the application UID, must not be world-writable or symlinks, and must meet the importer’s file size and type limits. Open **Import legacy data**, inspect and explicitly confirm. Import requires a fresh destination before connecting providers or running jobs.

The importer copies public client IDs and archives supported historical database rows for inspection. It does not assign old unscoped rows to an account, import tokens or reuse old cached audio. Reconnect each provider, preview live cards and approve any first replacement that needs review. Keep the original backup. A recognized old database already in the active data volume is backed up and migrated at startup, with old rows preserved separately. Unrecognized or newer schemas fail closed. See [operator notes](docs/operations.md) for troubleshooting and recovery details.

## Development and validation

Tests use an isolated Docker image and fake providers. Never mount household volumes or use real credentials in tests.

```sh
docker build --target test -t spot2yoto-test .
docker run --rm --network none spot2yoto-test
docker run --rm --network none spot2yoto-test ruff check --no-cache src tests
docker compose config --quiet
```

The browser smoke test uses disconnected fake credentials to check safe authentication failure. The separate offline journey test uses fake providers for a successful sync. The browser test needs a local runtime image, Python Playwright and its Chromium installation. See [developer guidance](CLAUDE.md). It exercises a local fake-provider journey, not physical playback or a NAS. See [security reporting](SECURITY.md) for vulnerability handling and [release handoff](docs/release.md) for remaining gates.
