"""Offline playlist and download validation tests."""

from types import SimpleNamespace

import pytest

from spot2yoto import download
from spot2yoto.exceptions import DownloadError, SpotifyError
from spot2yoto.spotify import _extract_playlist_id, fetch_playlist


@pytest.mark.parametrize(
    "value",
    [
        "http://open.spotify.com/playlist/A",
        "https://open.spotify.com.evil/playlist/A",
        "https://user@open.spotify.com/playlist/A",
        "https://open.spotify.com:444/playlist/A",
        "playlist/A",
    ],
)
def test_rejects_untrusted_playlist_references(value):
    with pytest.raises(SpotifyError):
        _extract_playlist_id(value)


def test_playlist_supports_old_and_new_item_shapes():
    item = {
        "id": "A",
        "type": "track",
        "name": "Song",
        "duration_ms": 1000,
        "artists": [{"name": "Artist"}],
    }
    data = {
        "name": "List",
        "snapshot_id": "s",
        "tracks": {
            "total": 2,
            "offset": 0,
            "items": [{"track": item}, {"item": {**item, "id": "B"}}],
        },
    }
    sp = SimpleNamespace(playlist=lambda *a, **k: {"snapshot_id": "s"} if k else data)
    assert [t.track_id for t in fetch_playlist(sp, "A").tracks] == ["A", "B"]


def test_incomplete_pagination_blocks():
    data = {"name": "List", "snapshot_id": "s", "tracks": {"total": 1, "items": []}}
    with pytest.raises(SpotifyError):
        fetch_playlist(SimpleNamespace(playlist=lambda *a, **k: data), "A")


def test_unverified_cache_is_not_a_hit(tmp_path, monkeypatch):
    (tmp_path / "A.mp3").write_bytes(b"not audio")
    monkeypatch.setattr(
        download, "_run", lambda *a: (_ for _ in ()).throw(DownloadError("attempted"))
    )
    with pytest.raises(DownloadError, match="attempted"):
        download.download_track("Song", "Artist", tmp_path, track_id="A", max_bytes=1)


def test_only_expected_staged_output_can_be_promoted(tmp_path, monkeypatch):
    def run(args, timeout, stop_requested=None):
        if args[0] == "yt-dlp":
            (tmp_path / "unrelated.mp3").write_bytes(b"not valid")
        return SimpleNamespace(stdout=b"{}")

    monkeypatch.setattr(download, "_run", run)
    with pytest.raises(DownloadError):
        download.download_track("Song", "Artist", tmp_path, track_id="A", max_bytes=1)
    assert not (tmp_path / "A.mp3").exists()


def test_real_audio_is_validated_and_cache_corruption_is_rejected(
    tmp_path, monkeypatch
):
    import subprocess

    fixture = tmp_path / "fixture.wav"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            str(fixture),
        ],
        check=True,
    )
    original_run = download._run
    calls = []

    def run(args, timeout, stop_requested=None):
        if args[0] == "yt-dlp":
            calls.append(args)
            dest = args[args.index("-o") + 1].replace("%(ext)s", "mp3")
            subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(fixture), dest], check=True
            )
            return SimpleNamespace(stdout=b"")
        return original_run(args, timeout)

    monkeypatch.setattr(download, "_run", run)
    cache = tmp_path / "cache"
    result = download.download_track(
        "Song", "Artist", cache, track_id="A", duration_ms=1000, max_bytes=1024 * 1024
    )
    assert result.exists() and len(calls) == 1
    assert (
        download.download_track(
            "Song",
            "Artist",
            cache,
            track_id="A",
            duration_ms=1000,
            max_bytes=1024 * 1024,
        )
        == result
    )
    assert len(calls) == 1
    result.write_bytes(b"corrupt")
    download.download_track(
        "Song", "Artist", cache, track_id="A", duration_ms=1000, max_bytes=1024 * 1024
    )
    assert len(calls) == 2


def test_spotify_session_rejects_redirects(monkeypatch):
    import requests

    from spot2yoto.spotify import _NoRedirectSession

    seen = {}

    def request(self, method, url, **kwargs):
        seen.update(kwargs)

    monkeypatch.setattr(requests.Session, "request", request)
    _NoRedirectSession().request(
        "GET", "https://api.spotify.com/v1/test", allow_redirects=True
    )
    assert seen["allow_redirects"] is False
