"""Disposable Compose-only fake providers; never imported by the application."""

from __future__ import annotations

import copy
import hashlib
import json
import signal
import socket
from pathlib import Path

from spot2yoto import service, sync
from spot2yoto.config import Settings
from spot2yoto.exceptions import DownloadError
from spot2yoto.models import (
    SpotifyPlaylist,
    SpotifyTrack,
    YotoCard,
    YotoTranscodeResult,
)
from spot2yoto.worker import Worker


def deny_network(*_args, **_kwargs):
    raise RuntimeError("Network disabled in fake worker")


socket.create_connection = deny_network
socket.socket.connect = deny_network
ledger_path = Path("/data/browser-fixture.json")
link = "https://open.spotify.com/playlist/playlist1"
card = YotoCard(card_id="card1", title="Fixture card", description=link)
initial = {
    "title": "Original",
    "content": {"chapters": [{"title": "Old track", "tracks": []}], "config": {}},
    "metadata": {"description": link},
}
if not ledger_path.exists():
    ledger_path.write_text(json.dumps(initial))


def playlist(_client, _url):
    track = SpotifyTrack(
        track_id="track1",
        name="Fixture song",
        artist="Artist",
        duration_ms=60000,
        spotify_url="",
        position=0,
    )
    return SpotifyPlaylist(
        playlist_id="playlist1",
        name="Fixture playlist",
        snapshot_id="1",
        tracks=[track],
    )


def download(
    _name,
    _artist,
    directory,
    _format,
    _track_id,
    duration_ms,
    *_args,
    youtube_video_id,
    on_youtube_match,
    approved_duration_ms=None,
):
    if youtube_video_id == "badLength01" and duration_ms is not None:
        error = DownloadError.media_failure(
            "duration_mismatch",
            duration_check={
                "spotify_seconds": 60,
                "downloaded_seconds": 623,
                "tolerance_seconds": 30,
            },
        )
        error.youtube_video_id = youtube_video_id
        raise error
    if on_youtube_match:
        on_youtube_match("firstVideo1")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "fixture.mp3"
    path.write_bytes((youtube_video_id or "firstVideo1").encode("ascii"))
    return path


class FakeYoto:
    def __init__(self, access_token):
        access_token()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def list_myo_cards(self):
        return [card]

    def get_content(self, _card_id):
        return json.loads(ledger_path.read_text())

    def upload_track(self, path, **_kwargs):
        audio = path.read_bytes()
        return YotoTranscodeResult(
            upload_id="upload1",
            transcoded_sha256=hashlib.sha256(audio).hexdigest(),
            duration=623 if audio == b"badLength01" else 60,
            file_size=len(audio),
            channels="stereo",
            format="mp3",
        )

    def update_content_body(self, card_id, body):
        ledger_path.write_text(json.dumps(copy.deepcopy(body)))
        return {"cardId": card_id}


def spotify_client(access_token):
    access_token()
    return object()


service.get_spotify_client = spotify_client
service.YotoClient = FakeYoto
sync.fetch_playlist = playlist
sync.download_track = download
worker = Worker(Settings.load())
for sig in (signal.SIGTERM, signal.SIGINT):
    signal.signal(sig, lambda *_: worker.stop_event.set())
worker.run()
