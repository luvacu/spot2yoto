# Spot2Yoto implementation plan

## Summary

Spot2Yoto finds Spotify playlist links in Yoto MYO card descriptions and
syncs them on a configurable schedule. Spotify supplies playlist metadata.
The worker finds audio separately. Use the web dashboard to set an admin
password, connect both providers, preview changes and view run logs.

The app runs as a web service and a worker from one portable Compose file.
On ARM64, 106 offline tests, Compose validation and a browser test with
simulated providers passed. The checked-in image is for local development.

## Open items

- [ ] Confirm provider and audio permissions. Finish the third-party license
  and notice review.
- [ ] Test live sign-in, token refresh, sync and restore with a disposable
  MYO card and permitted audio. Verify playback on a Yoto player.
- [ ] Test the release Compose file on standard Docker and Synology Container
  Manager. Verify scheduled runs across restarts, HTTPS callbacks, legacy
  import, backup, restore and rollback.
- [ ] Test and scan the final ARM64 and amd64 images. Review the 36 distinct
  unfixed advisories from the earlier scans against the final images.
- [ ] Confirm the Docker Hub repository and version. Verify the release
  workflow in an authorized staging registry, then publish the tested images
  and deliver a digest-pinned `docker-compose.yml` with its checksum.

[Release checklist](docs/release.md) · [Operations guide](docs/operations.md)
