"""Deterministic fingerprints for source plans and remote writable content."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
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


def _duration_delta(expected: dict, observed: dict) -> int | None:
    before, after = expected.get("duration"), observed.get("duration")
    if type(before) is int and type(after) is int and before > 0 and after > 0:
        return after - before
    return None


def matches_published_content(intended: dict, remote: dict) -> bool:
    """Compare a publication with Yoto's readback, accounting for derived fields."""
    expected = writable_content(intended)
    observed = deepcopy(writable_content(remote))
    try:
        total_delta = 0
        for expected_chapter, observed_chapter in zip(
            expected["content"]["chapters"],
            observed["content"]["chapters"],
            strict=True,
        ):
            for key in ("ambient", "availableFrom"):
                if key not in expected_chapter and observed_chapter.get(key) is None:
                    observed_chapter.pop(key, None)
            chapter_delta = 0
            for expected_track, observed_track in zip(
                expected_chapter["tracks"], observed_chapter["tracks"], strict=True
            ):
                if (
                    "ambient" not in expected_track
                    and observed_track.get("ambient") is None
                ):
                    observed_track.pop("ambient", None)
                # The readback can round an individual track up by one second.
                if _duration_delta(expected_track, observed_track) == 1:
                    observed_track["duration"] = expected_track["duration"]
                    chapter_delta += 1
            if (
                chapter_delta
                and _duration_delta(expected_chapter, observed_chapter) == chapter_delta
            ):
                observed_chapter["duration"] = expected_chapter["duration"]
            total_delta += chapter_delta
        expected_media = expected["metadata"]["media"]
        observed_media = observed["metadata"]["media"]
        if (
            total_delta
            and _duration_delta(expected_media, observed_media) == total_delta
        ):
            observed_media["duration"] = expected_media["duration"]
        if "readableFileSize" in expected_media:
            observed_media.setdefault(
                "readableFileSize", expected_media["readableFileSize"]
            )
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    return fingerprint(expected) == fingerprint(observed)
