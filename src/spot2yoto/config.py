"""Deployment settings. Operator preferences live in the local database."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .exceptions import ConfigError
from .models import DownloadConfig, SyncConfig


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path("/data")
    credentials_dir: Path = Path("/credentials")
    web_private_dir: Path = Path("/web-private")
    setup_dir: Path = Path("/setup")
    legacy_dir: Path = Path("/legacy")
    cache_dir: Path = Path("/cache")
    public_base_url: str = "http://127.0.0.1:8080"
    trusted_proxy: bool = False
    cache_max_bytes: int = 2 * 1024**3
    track_max_bytes: int = 200 * 1024**2
    sync: SyncConfig = field(default_factory=SyncConfig)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "state.db"

    @property
    def download(self) -> DownloadConfig:
        return DownloadConfig(output_dir=str(self.cache_dir / "downloads"))

    @classmethod
    def load(cls, environ: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if environ is None else environ
        base = env.get("PUBLIC_BASE_URL", cls.public_base_url).removesuffix("/")
        try:
            url = urlsplit(base)
            if (
                not url.hostname
                or url.username is not None
                or url.port == 0
                or url.path
                or url.query
                or url.fragment
                or "*" in base
                or any(c.isspace() or c in "\\?#" for c in base)
                or not (
                    url.scheme == "https"
                    or (url.scheme == "http" and url.hostname in ("127.0.0.1", "::1"))
                )
            ):
                raise ValueError
        except ValueError:
            raise ConfigError(
                "PUBLIC_BASE_URL must be an HTTPS origin or HTTP loopback origin."
            ) from None
        proxy = env.get("TRUSTED_PROXY", "false").lower()
        if proxy not in {"true", "false"}:
            raise ConfigError("TRUSTED_PROXY must be true or false.")
        paths = {}
        for name in (
            "data_dir",
            "credentials_dir",
            "web_private_dir",
            "setup_dir",
            "legacy_dir",
            "cache_dir",
        ):
            path = Path(env.get("SPOT2YOTO_" + name.upper(), getattr(cls, name)))
            if not path.is_absolute() or path == Path("/") or ".." in path.parts:
                raise ConfigError(f"Invalid absolute directory for {name}.")
            paths[name] = path
        return cls(**paths, public_base_url=base, trusted_proxy=proxy == "true")
