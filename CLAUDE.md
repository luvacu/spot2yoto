# Repository guidance

Spot2Yoto is browser-operated. Flask handles setup, accounts, preview, run history and schedule changes. A separate worker calls `SyncService`. Spotify provides metadata, while yt-dlp searches a separate source for audio and FFmpeg converts it. Do not describe the audio as downloaded from Spotify or assume a search match is correct.

## Validation

Use isolated Docker storage and fake providers. Never run destructive tests against household cards or mount real credentials. The test target's default command runs pytest offline:

```sh
docker build --target test -t spot2yoto-test .
docker run --rm --network none spot2yoto-test
docker run --rm --network none spot2yoto-test ruff check --no-cache src tests
docker compose config --quiet
```

For the browser smoke test, build the runtime image as `spot2yoto:local`, install Python Playwright and Chromium, then run `python tests/browser_smoke.py` on a host with Docker access. It creates isolated project resources. Inspect the test before running it. Run the checks appropriate to a change and record actual results. Mock tests do not establish NAS compatibility, provider behavior or physical playback.

First setup is password-only. The first visitor who submits and confirms a valid passphrase becomes the sole administrator. Keep fresh deployments private until setup is complete. Setup signs the administrator directly into the overview. There is no password reset or recovery route, file or code. Old recovery codes are not accepted. Existing administrators are preserved, and password changes require the current password.

## Code and safety boundaries

- `web/` serves authenticated browser flows. `worker.py` owns scheduling, the sync lock and run lifecycle. `service.py` isolates account outcomes.
- `state.py` and `migrations.py` manage SQLite, the durable queue, account-scoped state, reviews and the card-write journal. `sync.py`, `manifest.py` and `recovery.py` plan, publish and reconcile. Provider, credential and media modules hold external boundaries.
- Preserve ordered playlist merging, complete-source checks, staged media, the durable journal before a remote write, read-back confirmation and recovery without automatic reposting. Keep token-bearing URLs, raw provider errors and secrets out of events and logs.
- State, credentials, the session signing key and media cache are separate paths. Use temporary injected paths and fake credentials in tests. Never use an operator's home, tokens or database.
- The checked-in Compose image is a local development marker. Release publication is a separate manual, environment-gated process. Do not trigger it as part of implementation. See [release handoff](docs/release.md).
