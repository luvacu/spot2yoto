"""Offline provider integration against a loopback-only fake HTTP peer."""

from __future__ import annotations

import json
import secrets
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from spot2yoto.config import Settings
from spot2yoto.spotify import fetch_playlist, get_spotify_client
from spot2yoto.state import StateDB
from spot2yoto.tokens import Credentials
from spot2yoto.web import create_app
from spot2yoto.yoto_client import YotoClient


@pytest.fixture
def peer(monkeypatch):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def reply(self, body, status=200):
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            seen.append(("POST", self.path, dict(self.headers), body))
            if self.path != "/token":
                return self.reply({"error": "unexpected"}, 404)
            form = parse_qs(body.decode())
            grant = form.get("grant_type", [""])[0]
            if grant == "authorization_code":
                return self.reply(
                    {
                        "access_token": "oauth-access-secret",
                        "refresh_token": "oauth-refresh-secret",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                        "scope": "user:content:manage offline_access",
                    }
                )
            if grant == "refresh_token":
                return self.reply(
                    {
                        "access_token": "refreshed-access-secret",
                        "refresh_token": "rotated-refresh-secret",
                        "token_type": "Bearer",
                        "expires_in": 3600,
                    }
                )
            self.reply({"error": "unexpected"}, 400)

        def do_GET(self):
            seen.append(("GET", self.path, dict(self.headers), b""))
            parsed = urlsplit(self.path)
            if parsed.path != "/v1/playlists/abc123":
                return self.reply({"error": "unexpected"}, 404)
            if parse_qs(parsed.query).get("fields") == ["snapshot_id"]:
                return self.reply({"snapshot_id": "snapshot"})
            self.reply(
                {
                    "name": "Example",
                    "snapshot_id": "snapshot",
                    "tracks": {
                        "items": [
                            {
                                "track": {
                                    "id": "track1",
                                    "name": "Song",
                                    "duration_ms": 60000,
                                    "artists": [{"name": "Artist"}],
                                    "album": {"images": []},
                                    "type": "track",
                                }
                            }
                        ],
                        "total": 1,
                        "offset": 0,
                        "next": None,
                    },
                    "images": [],
                }
            )

        def do_PUT(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length)
            seen.append(("PUT", self.path, dict(self.headers), body))
            if self.path != "/upload?signature=fake-signature-secret":
                return self.reply({"error": "unexpected"}, 404)
            self.reply({})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    original_connect = socket.socket.connect

    def loopback_only(sock, address):
        if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1"):
            raise AssertionError("Unexpected outbound network request")
        return original_connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", loopback_only)
    yield f"http://127.0.0.1:{server.server_port}", seen
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def test_provider_http_boundaries(peer, tmp_path, monkeypatch, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    from spot2yoto import tokens, yoto_client
    from spot2yoto.web import oauth_routes

    base, seen = peer
    monkeypatch.setitem(tokens.TOKEN_ENDPOINTS, "yoto", base + "/token")
    monkeypatch.setitem(oauth_routes.TOKEN_ENDPOINTS, "yoto", base + "/token")
    # The upload URL policy requires a public HTTPS provider host; redirect only
    # this test's validation boundary to a loopback peer, preserving the real PUT.
    monkeypatch.setattr(
        yoto_client,
        "_validate_media_url",
        lambda url, allowed: (
            (url, urlsplit(base).netloc)
            if url.startswith(base + "/upload?")
            else pytest.fail("unexpected upload URL")
        ),
    )
    paths = {
        name: tmp_path / name
        for name in (
            "data_dir",
            "credentials_dir",
            "web_private_dir",
            "setup_dir",
            "legacy_dir",
            "cache_dir",
        )
    }
    for path in paths.values():
        path.mkdir()
    settings = Settings(**paths)
    app = create_app(settings)
    app.config.update(
        TESTING=True, WTF_CSRF_ENABLED=False, SERVER_NAME="127.0.0.1:8080"
    )
    code = secrets.token_urlsafe(32)
    (settings.setup_dir / "claim.txt").write_text(code)
    browser = app.test_client()
    assert (
        browser.post(
            "/setup",
            data={
                "claim_code": code,
                "password": "long correct passphrase",
                "password_confirm": "long correct passphrase",
            },
        ).status_code
        == 200
    )
    assert (
        browser.post(
            "/connections/settings", data={"provider": "yoto", "client_id": "client-id"}
        ).status_code
        == 303
    )
    start = browser.post("/connections/yoto/start", data={"label": "Family"})
    query = parse_qs(urlsplit(start.location).query)
    assert query["code_challenge_method"] == ["S256"]
    callback = browser.get(
        "/oauth/yoto/callback",
        query_string={"state": query["state"][0], "code": "authorization-code-secret"},
    )
    assert callback.status_code == 303
    with StateDB(settings.db_path) as db:
        connection_id = db.conn.execute("SELECT id FROM connections").fetchone()[0]
        credentials = Credentials(settings, db)
        stored = credentials.store.load(connection_id)
        assert stored["access_token"] == "oauth-access-secret"
        stored["expires_at"] = 0
        credentials.store.save(connection_id, stored)
        assert credentials.access_token(connection_id) == "refreshed-access-secret"
        assert (
            credentials.store.load(connection_id)["refresh_token"]
            == "rotated-refresh-secret"
        )

    spotify = get_spotify_client(lambda force: "spotify-bearer-secret")
    spotify.prefix = base + "/v1/"
    playlist = fetch_playlist(spotify, "abc123")
    assert [track.track_id for track in playlist.tracks] == ["track1"]
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"fake-audio")
    with YotoClient(lambda force: "yoto-bearer-secret") as client:
        client.upload_file(base + "/upload?signature=fake-signature-secret", audio)

    assert [(method, urlsplit(path).path) for method, path, _, _ in seen] == [
        ("POST", "/token"),
        ("POST", "/token"),
        ("GET", "/v1/playlists/abc123"),
        ("GET", "/v1/playlists/abc123"),
        ("PUT", "/upload"),
    ]
    authorization = parse_qs(seen[0][3].decode())
    assert authorization["code"] == ["authorization-code-secret"]
    assert len(authorization["code_verifier"][0]) >= 43
    refresh = parse_qs(seen[1][3].decode())
    assert refresh["refresh_token"] == ["oauth-refresh-secret"]
    assert all(
        headers.get("Authorization") == "Bearer spotify-bearer-secret"
        for _, _, headers, _ in seen[2:4]
    )
    _, _, upload_headers, upload_bytes = seen[-1]
    assert "Authorization" not in upload_headers
    assert upload_bytes == b"fake-audio"
    logs = caplog.text
    for secret in (
        "authorization-code-secret",
        "oauth-refresh-secret",
        "refreshed-access-secret",
        "spotify-bearer-secret",
        "yoto-bearer-secret",
        "fake-signature-secret",
    ):
        assert secret not in logs
