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
        return SimpleNamespace(stdout=b"firstVideo1\n")

    monkeypatch.setattr(download, "_run", run)
    with pytest.raises(DownloadError):
        download.download_track("Song", "Artist", tmp_path, track_id="A", max_bytes=1)
    assert not (tmp_path / "A.mp3").exists()


def test_media_process_reports_http_failure_without_stderr(monkeypatch):
    import subprocess
    import sys

    def popen(_args, **kwargs):
        return real_popen(
            [
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('x' * 65536 + '\\nHTTP Error 403 https://example.test/?token=CANARY'); sys.exit(7)",
            ],
            **kwargs,
        )

    real_popen = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", popen)
    with pytest.raises(DownloadError) as raised:
        download._run(["yt-dlp"], 10)
    error = raised.value
    assert (error.tool, error.exit_code, error.http_status) == ("yt-dlp", 7, 403)
    assert error.detail == "http_error"
    assert "CANARY" not in str(error)


@pytest.mark.parametrize(
    ("expected_ms", "actual", "allowed", "accepted"),
    [
        (60_000, 32, 30, True),
        (60_000, 90, 30, True),
        (60_000, 90.5, 30, False),
        (360_000, 396, 36, True),
        (360_000, 397, 36, False),
    ],
)
def test_audio_duration_uses_relaxed_tolerance(
    tmp_path, monkeypatch, expected_ms, actual, allowed, accepted
):
    import json

    path = tmp_path / "audio.mp3"
    path.write_bytes(b"mock audio")
    probe = {"streams": [{"codec_type": "audio"}], "format": {"duration": actual}}
    monkeypatch.setattr(
        download, "_run", lambda *_: SimpleNamespace(stdout=json.dumps(probe))
    )
    if accepted:
        assert download._validate(path, expected_ms, 1024)["duration"] == actual
    else:
        with pytest.raises(DownloadError) as raised:
            download._validate(path, expected_ms, 1024)
        assert raised.value.detail == "duration_mismatch"
        assert raised.value.duration_check == {
            "spotify_seconds": expected_ms / 1000,
            "downloaded_seconds": actual,
            "tolerance_seconds": allowed,
        }
        assert (
            download._validate(
                path, expected_ms, 1024, approved_duration_ms=round(actual * 1000)
            )["duration"]
            == actual
        )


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
            video_id = (
                args[-1].split("?v=")[-1]
                if args[-1].startswith("https://")
                else "firstVideo1"
            )
            return SimpleNamespace(stdout=f"{video_id}\n".encode())
        return original_run(args, timeout)

    monkeypatch.setattr(download, "_run", run)
    cache = tmp_path / "cache"
    options = {"track_id": "A", "duration_ms": 1000, "max_bytes": 1024 * 1024}
    matches = []
    result = download.download_track(
        "Song", "Artist", cache, on_youtube_match=matches.append, **options
    )
    assert result.exists() and len(calls) == 1
    assert matches == ["firstVideo1"]
    assert download.download_track("Song", "Artist", cache, **options) == result
    assert len(calls) == 1
    result.write_bytes(b"corrupt")
    download.download_track("Song", "Artist", cache, **options)
    assert len(calls) == 2
    download.download_track(
        "Song", "Artist", cache, youtube_video_id="secondVid02", **options
    )
    assert (
        len(calls) == 3
        and calls[-1][-1] == "https://www.youtube.com/watch?v=secondVid02"
    )
    download.download_track(
        "Song", "Artist", cache, youtube_video_id="secondVid02", **options
    )
    assert len(calls) == 3

    longer_spotify = {**options, "duration_ms": 120_000}
    with pytest.raises(DownloadError) as raised:
        download.download_track(
            "Song", "Artist", cache, youtube_video_id="secondVid02", **longer_spotify
        )
    assert raised.value.detail == "duration_mismatch"
    assert raised.value.youtube_video_id == "secondVid02"
    approved_ms = round(raised.value.duration_check["downloaded_seconds"] * 1000)
    assert (
        download.download_track(
            "Song",
            "Artist",
            cache,
            youtube_video_id="secondVid02",
            approved_duration_ms=approved_ms,
            **longer_spotify,
        )
        == result
    )
    assert len(calls) == 4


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
