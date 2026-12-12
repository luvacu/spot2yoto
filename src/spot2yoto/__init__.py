"""spot2yoto — Sync Spotify playlists to Yoto MYO cards."""

import logging
from importlib.metadata import version

# These libraries include bearer headers, OAuth parameters or signed upload
# URLs in diagnostic records. Only our structured Reporter logs provider work.
for _name in ("spotipy.client", "httpx", "httpcore", "urllib3", "authlib"):
    logging.getLogger(_name).setLevel(logging.CRITICAL + 1)

__version__ = version("spot2yoto")

__all__ = ["__version__"]
