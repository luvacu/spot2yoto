# Operator notes

Start with [the setup guide](../README.md). These notes describe the current implementation. Live provider, NAS and rollback drills remain release gates.

## Setup and access

On a fresh installation, the first visitor to submit and confirm a valid passphrase at `/setup` becomes the sole administrator. Keep the default loopback binding and complete setup privately before enabling a remote proxy. Choose a passphrase of at least 14 characters and save the displayed recovery code. No setup file or code from container logs is required. Existing administrators remain in place on upgrade.

If both password and recovery code are lost, create a private `setup/recover.txt` containing a fresh random base64url code encoding at least 32 bytes. Uncomment the optional `./setup:/setup:ro` web mount, grant UID/GID `10001:10001` read and directory traversal access, and recreate the web service. Enter the code and a new passphrase on the recovery page, save the replacement recovery code, then remove the file and mount. Recovery invalidates sessions and pending OAuth attempts.

For remote access, configure an HTTPS reverse proxy with the exact `PUBLIC_BASE_URL`. The default `127.0.0.1` binding only reaches the host itself. With `TRUSTED_PROXY=true`, one forwarded hop is trusted, so the proxy must overwrite forwarded headers and direct access to the upstream port must be blocked. Do not log callback query strings. In a Synology project, verify the host firewall, proxy reachability and file permissions yourself. No DSM version or device is certified here.

The web process uses `data`, `credentials` and `web-private`. The read-only setup mount is optional and used only for owner emergency recovery. The worker uses `data`, `credentials` and `cache`. Protect them from other users. Both processes can access tokens. The data volume must provide reliable local POSIX locks. A process health check and heartbeat are separate from a successful provider operation.

## Troubleshooting

- **Setup unavailable.** Check whether an administrator already exists. Setup is disabled once the administrator has been created.
- **Worker offline or queued run.** Check the worker container and its logs in your container manager. Verify volume ownership and space. A queued job survives a restart. A heartbeat older than 90 seconds is stale.
- **Authentication or permissions.** Open Connections and reconnect the affected account. Check the exact callback URI, registered client ID and provider consent. Changing the public client ID invalidates existing connections for that provider. Revocation at the provider may be separate from local disconnect.
- **No links.** Add valid Spotify playlist links in a MYO description and run Preview. A failed account or inaccessible playlist is not proof that there are no links. Removing links does not instruct the application to clear a card.
- **Blocked, failed or uncertain card.** Read the run and card detail. A missing source, ambiguous media or concurrent remote change blocks publication. If the response to a write was lost, let recovery compare the live card with its journal. Never assume a timeout means the write failed. Use a new preview and explicit review if requested.
- **Space or permission errors.** Keep data and locks on a local filesystem, check free space and access for UID/GID 10001, and preserve backups before cleanup. Cache media is disposable after stopping the worker. Credentials, state and web signing key are not. Logs rotate in the supplied Compose file. `docker compose logs web worker` is an optional diagnostic. Sanitize it before sharing.

## Migration

Stop all old writers and cron jobs. Back up the old files. On a fresh deployment with the schedule paused, create the administrator before connecting providers or running jobs. Mount a consistent stopped copy as `./legacy:/legacy:ro` and use **Import legacy data** to inspect and explicitly import. The fixed input names and restrictions are in the [README](../README.md). Supported v0 rows are archived for inspection, not assigned to a provider account. Public client IDs can be imported, but old credentials and media are not. Reconnect and preview before publication. Keep the originals and unmount the legacy directory after import. A fresh-destination requirement prevents overwriting active settings, connections or run history.

When upgrading an existing data volume, both services use the migration lock. A supported legacy database is backed up and its rows preserved separately. An unrecognized or newer version refuses startup. Avoid removing migration backups until a tested restore exists.

## Backup, restore and rollback

1. Pause scheduling and stop both services. Confirm all writers have stopped before copying volumes.
2. Save consistent copies of `data`, `credentials` and `web-private` together in protected storage. Cache can be recreated. Record the image reference and Compose file. Do not put credentials in the record.
3. Test restore into fresh volumes with a compatible image and scheduling paused. Verify login, connection health and a preview. Credentials may need reconnecting if refresh tokens rotated after the backup.
4. For rollback, retain the failed state separately, restore a backup from before the upgrade and use its compatible pinned image. Reconcile unresolved writes against live cards before enabling schedules. Restoring local state does not reverse a remote update. Do not run an old binary against a newer schema.

Runs is bounded by age and count. Confirmed recovery versions are limited and unresolved journal records are retained. Card restore depends on the availability of the saved media and current provider behavior. Test the complete recovery procedure on disposable data before relying on it.
