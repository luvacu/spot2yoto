"""Strict Spotify playlist reads. No interactive authentication is performed here."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

import requests
import spotipy

from spot2yoto.exceptions import AuthError, SpotifyError
from spot2yoto.models import SpotifyPlaylist, SpotifyTrack

_ID = re.compile(r"^[A-Za-z0-9]{1,64}$")


def _extract_playlist_id(value: str) -> str:
    if _ID.fullmatch(value):
        return value
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError as exc:
        raise SpotifyError("Invalid playlist reference") from exc
    parts = url.path.strip("/").split("/")
    if (
        url.scheme != "https"
        or url.hostname != "open.spotify.com"
        or url.username
        or url.password
        or port not in (None, 443)
        or len(parts) != 2
        or parts[0] != "playlist"
        or not _ID.fullmatch(parts[1])
    ):
        raise SpotifyError("Invalid playlist reference")
    return parts[1]


class _NoRedirectSession(requests.Session):
    def request(self, method, url, **kwargs):
        kwargs["allow_redirects"] = False
        return super().request(method, url, **kwargs)


class _CredentialSpotify(spotipy.Spotify):
    def __init__(self, access_token):
        self._credential = access_token
        super().__init__(
            auth=access_token(False),
            requests_session=_NoRedirectSession(),
            retries=0,
            status_retries=0,
            requests_timeout=30,
        )

    def _internal_call(self, method, url, payload, params):
        self._auth = self._credential(False)
        try:
            return super()._internal_call(method, url, payload, params)
        except spotipy.SpotifyException as exc:
            if exc.http_status != 401 or method.upper() != "GET":
                raise
            self._auth = self._credential(True)
            return super()._internal_call(method, url, payload, params)


def get_spotify_client(access_token) -> spotipy.Spotify:
    """Construct an authenticated client without interactive authentication."""
    return _CredentialSpotify(access_token)


def _extract_track(entry: dict) -> dict | None:
    if not isinstance(entry, dict):
        return None
    track = entry.get("item") if "item" in entry else entry.get("track")
    return track if isinstance(track, dict) else None


def _read_playlist(sp: spotipy.Spotify, playlist_id: str) -> SpotifyPlaylist:
    data = sp.playlist(playlist_id)
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("name"), str)
        or not 0 < len(data["name"]) <= 500
        or not isinstance(data.get("snapshot_id"), str)
        or not 0 < len(data["snapshot_id"]) <= 500
    ):
        raise SpotifyError("Incomplete playlist metadata")
    page = data.get("tracks") if "tracks" in data else data.get("items")
    if not isinstance(page, dict):
        raise SpotifyError("Incomplete playlist items")
    tracks: list[SpotifyTrack] = []
    seen_pages: set[str] = set()
    position = 0
    expected_total = page.get("total")
    if (
        not isinstance(expected_total, int)
        or isinstance(expected_total, bool)
        or not 0 <= expected_total <= 10000
    ):
        raise SpotifyError("Invalid playlist size")
    while True:
        items = page.get("items")
        if not isinstance(items, list):
            raise SpotifyError("Incomplete playlist page")
        if (
            page.get("offset", position) != position
            or page.get("total", expected_total) != expected_total
        ):
            raise SpotifyError("Inconsistent playlist pagination")
        for entry in items:
            t = _extract_track(entry)
            if (
                not t
                or t.get("is_local")
                or t.get("type", "track") != "track"
                or not isinstance(t.get("id"), str)
                or not _ID.fullmatch(t["id"])
                or not isinstance(t.get("name"), str)
                or not 0 < len(t["name"]) <= 500
                or not isinstance(t.get("duration_ms"), int)
                or not 0 < t["duration_ms"] <= 24 * 3600 * 1000
            ):
                raise SpotifyError("Unsupported or incomplete playlist item")
            artists = t.get("artists")
            if (
                not isinstance(artists, list)
                or not artists
                or any(
                    not isinstance(a, dict)
                    or not isinstance(a.get("name"), str)
                    or not 0 < len(a["name"]) <= 500
                    for a in artists
                )
            ):
                raise SpotifyError("Incomplete track artist")
            images = (t.get("album") or {}).get("images") or []
            tracks.append(
                SpotifyTrack(
                    track_id=t["id"],
                    name=t["name"],
                    artist=", ".join(a["name"] for a in artists),
                    duration_ms=t["duration_ms"],
                    spotify_url=(t.get("external_urls") or {}).get("spotify", ""),
                    position=position,
                    album_image_url=images[0].get("url", "") if images else "",
                )
            )
            position += 1
        next_url = page.get("next")
        if not next_url:
            break
        parsed = urlsplit(next_url)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "api.spotify.com"
            or parsed.port not in (None, 443)
            or parsed.username
            or parsed.password
            or parsed.path
            not in (
                f"/v1/playlists/{playlist_id}/tracks",
                f"/v1/playlists/{playlist_id}/items",
            )
            or next_url in seen_pages
            or not items
        ):
            raise SpotifyError("Invalid playlist continuation")
        seen_pages.add(next_url)
        page = sp.next(page)
        if not isinstance(page, dict):
            raise SpotifyError("Missing playlist page")
    if expected_total is not None and (
        not isinstance(expected_total, int) or position != expected_total
    ):
        raise SpotifyError("Incomplete playlist items")
    check = sp.playlist(playlist_id, fields="snapshot_id")
    if not isinstance(check, dict) or check.get("snapshot_id") != data["snapshot_id"]:
        raise SpotifyError("Playlist changed during read")
    images = data.get("images") or []
    return SpotifyPlaylist(
        playlist_id=playlist_id,
        name=data["name"],
        snapshot_id=data["snapshot_id"],
        tracks=tracks,
        cover_image_url=images[0].get("url", "") if images else "",
    )


def fetch_playlist(sp: spotipy.Spotify, playlist_url: str) -> SpotifyPlaylist:
    playlist_id = _extract_playlist_id(playlist_url)
    for attempt in range(2):
        try:
            return _read_playlist(sp, playlist_id)
        except AuthError:
            raise
        except SpotifyError as exc:
            if attempt == 0 and str(exc) in (
                "Playlist changed during read",
                "Inconsistent playlist pagination",
            ):
                continue
            raise
        except spotipy.SpotifyException as exc:
            error = SpotifyError("Playlist read failed")
            error.status_code = exc.http_status
            try:
                seconds = int((exc.headers or {}).get("Retry-After", 60))
            except (TypeError, ValueError):
                seconds = 60
            import time

            error.retry_at = int(time.time()) + max(1, seconds)
            raise error from exc
        except Exception as exc:
            raise SpotifyError("Playlist read failed") from exc
    raise SpotifyError("Playlist read failed")
