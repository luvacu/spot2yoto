# Security

Do not put credentials, setup codes, session keys, private card descriptions or token-bearing URLs in public issues, logs, screenshots or pull requests. Report a suspected vulnerability privately to a repository maintainer through an established private channel. If no private channel is available, ask a maintainer how to report it without posting the details publicly. Do not test against another person's account or cards.

The dashboard is intended for a private single-administrator deployment. Protect the host and Docker access. Both application services can read provider credentials. Use the loopback binding or a protected HTTPS reverse proxy, keep the setup directory and all persistent volumes private, and follow [the operator guide](docs/operations.md). Provider tokens and the session signing key are separate from SQLite but must be protected and backed up with it. Local filesystem locking is required. Do not put live SQLite or lock files on SMB/NFS.

This repository is not yet a certified production release. The offline checks, image build and browser smoke test cannot establish provider permissions, content rights, NAS security or physical playback. Complete the [release gates](docs/release.md) before distribution, and keep the image and bundled downloader maintained after release.

The release image removes unused system pip and ensurepip and clears public credentials embedded in an unrelated upstream extractor. These measures do not replace dependency scans or a complete license and notice review. Review the final image, including layers and build metadata, before release and rescan published images as advisories change.
