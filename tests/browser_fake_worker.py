"""Disposable Compose-only fake providers; never imported by the application."""

from __future__ import annotations

import copy
import json
import signal
import socket
from pathlib import Path

from spot2yoto import service, sync
from spot2yoto.config import Settings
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


def download(_name, _artist, directory, *_args):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "fixture.mp3"
    path.write_bytes(b"fixture audio")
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

    def upload_track(self, _path, **_kwargs):
        return YotoTranscodeResult(
            upload_id="upload1",
            transcoded_sha256="a" * 64,
            duration=60,
            file_size=13,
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
