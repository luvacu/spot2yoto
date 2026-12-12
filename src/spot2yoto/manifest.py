"""Deterministic fingerprints for source plans and remote writable content."""

from __future__ import annotations

import hashlib
import json
from urllib.parse import urlsplit, urlunsplit

MANIFEST_VERSION = "3"


def stable_url(value: str) -> str:
    if not value:
        return ""
    url = urlsplit(value)
    return urlunsplit((url.scheme, url.netloc, url.path, "", ""))


def fingerprint(value: object) -> str:
    encoded = json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def source_fingerprint(playlists, tracks, settings=None) -> str:
    return fingerprint(
        {
            "version": MANIFEST_VERSION,
            "playlists": [
                {
                    "id": p.playlist_id,
                    "snapshot": p.snapshot_id,
                    "name": p.name,
                    "cover": stable_url(p.cover_image_url),
                }
                for p in playlists
            ],
            "tracks": [
                {
                    "id": t.track_id,
                    "name": t.name,
                    "artist": t.artist,
                    "duration_ms": t.duration_ms,
                    "art": stable_url(t.album_image_url),
                }
                for t in tracks
            ],
            "settings": settings or {},
        }
    )


def writable_content(value: dict) -> dict:
    """Keep the writable card representation while excluding server-managed fields."""
    value = value.get("card", value)
    value = (
        value.get("content", value)
        if "title" not in value
        and isinstance(value.get("content"), dict)
        and "title" in value["content"]
        else value
    )
    return {key: value[key] for key in ("title", "content", "metadata") if key in value}


def remote_fingerprint(value: dict) -> str:
    return fingerprint(writable_content(value))
