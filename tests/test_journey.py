"""Offline browser-to-worker journey across accounts, scheduling and recovery."""

from __future__ import annotations

import copy
import json
import time
import uuid

from spot2yoto import service, sync
from spot2yoto.config import Settings
from spot2yoto.exceptions import SpotifyError
from spot2yoto.models import (
    SpotifyPlaylist,
    SpotifyTrack,
    YotoCard,
    YotoTranscodeResult,
)
from spot2yoto.state import StateDB
from spot2yoto.tokens import TokenStore
from spot2yoto.web import create_app
from spot2yoto.worker import Worker


def test_browser_worker_reference_journey(tmp_path, monkeypatch):
    paths = {
        name: tmp_path / name
        for name in (
            "data_dir",
            "credentials_dir",
            "web_private_dir",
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
    client = app.test_client()
    setup_page = client.get("/setup")
    assert setup_page.status_code == 200 and b"claim_code" not in setup_page.data
    assert (
        client.post(
            "/setup",
            data={
                "password": "long correct passphrase",
                "password_confirm": "long correct passphrase",
            },
        ).status_code
        == 303
    )

    # Setup is one-use and the existing password survives app recreation.
    recreated = create_app(settings)
    recreated.config.update(
        TESTING=True, WTF_CSRF_ENABLED=False, SERVER_NAME="127.0.0.1:8080"
    )
    returning = recreated.test_client()
    assert returning.get("/setup").status_code == 404
    assert (
        returning.post(
            "/setup",
            data={
                "password": "another long password",
                "password_confirm": "another long password",
            },
        ).status_code
        == 404
    )
    assert (
        returning.post(
            "/login", data={"password": "long correct passphrase"}
        ).status_code
        == 303
    )

    spotify, account_a, account_b = (str(uuid.uuid4()) for _ in range(3))
    store = TokenStore(settings.credentials_dir)
    with StateDB(settings.db_path) as db:
        for ident, provider, label in (
            (spotify, "spotify", "Spotify"),
            (account_a, "yoto", "A family"),
            (account_b, "yoto", "B family"),
        ):
            db.conn.execute(
                "INSERT INTO connections(id,provider,label,status) VALUES(?,?,?,?)",
                (ident, provider, label, "connected"),
            )
            store.save(
                ident,
                {
                    "provider": provider,
                    "generation": 1,
                    "access_token": ident,
                    "refresh_token": "fake",
                    "expires_at": time.time() + 3600,
                },
            )

    link = lambda name: f"https://open.spotify.com/playlist/{name}"
    cards = {
        account_a: [
            YotoCard(
                card_id="cardA", title="A", description=f"{link('P1')} {link('P2')}"
            ),
            YotoCard(card_id="cardC", title="C", description="No playlist"),
        ],
        account_b: [YotoCard(card_id="cardB", title="B", description=link("P3"))],
    }
    ledger = {
        (account, card.card_id): {
            "title": card.title,
            "content": {"chapters": [], "config": {}},
            "metadata": {"description": card.description},
        }
        for account, entries in cards.items()
        for card in entries
    }
    writes = []
    fail = {"source": False, "response": False}
    track_ids = {"P1": ["one", "two"], "P2": ["two", "three"], "P3": ["four"]}
    snapshot = {"P1": 1, "P2": 1, "P3": 1}

    def fetch(_sp, url):
        name = url.rsplit("/", 1)[-1]
        if name == "P2" and fail["source"]:
            raise SpotifyError("offline fake")
        tracks = [
            SpotifyTrack(
                track_id=ident,
                name=ident,
                artist="Artist",
                duration_ms=60000,
                spotify_url="",
                position=i,
            )
            for i, ident in enumerate(track_ids[name])
        ]
        return SpotifyPlaylist(
            playlist_id=name, name=name, snapshot_id=str(snapshot[name]), tracks=tracks
        )

    def download(_name, _artist, directory, *_args):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "audio.mp3"
        path.write_bytes(b"fake audio")
        return path

    class FakeYoto:
        def __init__(self, token):
            self.account = token()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def list_myo_cards(self):
            return cards[self.account]

        def get_content(self, card_id):
            return copy.deepcopy(ledger[self.account, card_id])

        def upload_track(self, _path, **_kwargs):
            return YotoTranscodeResult(
                upload_id="upload",
                transcoded_sha256="a" * 64,
                duration=60,
                file_size=10,
                channels="stereo",
                format="mp3",
            )

        def update_content_body(self, card_id, body):
            writes.append((self.account, card_id))
            ledger[self.account, card_id] = copy.deepcopy(body)
            if fail["response"] and card_id == "cardA":
                fail["response"] = False
                raise TimeoutError("fake response lost")
            return {"cardId": card_id}

    monkeypatch.setattr(service, "get_spotify_client", lambda _token: object())
    monkeypatch.setattr(service, "YotoClient", FakeYoto)
    monkeypatch.setattr(sync, "fetch_playlist", fetch)
    monkeypatch.setattr(sync, "download_track", download)
    now = [int(time.time())]
    worker = Worker(settings, clock=lambda: now[0])

    def submit(mode):
        response = client.post("/runs", data={"mode": mode})
        assert response.status_code == 303
        run_id = response.location.rsplit("/", 1)[-1]
        worker.dispatch()
        assert client.get(response.location).status_code == 200
        with StateDB(settings.db_path) as db:
            run = dict(
                db.conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            )
            results = [
                dict(row)
                for row in db.conn.execute(
                    "SELECT * FROM run_cards WHERE run_id=?", (run_id,)
                )
            ]
        return run, {row["card_id"]: row for row in results}

    preview, preview_cards = submit("preview")
    assert preview["status"] == "success"
    assert set(preview_cards) == {"cardA", "cardB"}
    assert not writes

    fail["source"] = True
    partial, results = submit("sync")
    assert partial["status"] == "partial"
    assert results["cardA"]["outcome"] == "failed"
    assert results["cardB"]["outcome"] == "updated"
    assert writes == [(account_b, "cardB")]
    with StateDB(settings.db_path) as db:
        assert db.get_confirmed_card(account_a, "cardA") is None
        assert db.get_confirmed_card(account_b, "cardB") is not None

    fail["source"] = False
    assert (
        client.post(
            "/schedule", data={"enabled": "on", "interval_hours": "1", "revision": "0"}
        ).status_code
        == 303
    )
    now[0] += 3 * 3600 + 1
    worker.dispatch()
    with StateDB(settings.db_path) as db:
        scheduled = db.conn.execute(
            "SELECT * FROM runs WHERE trigger='scheduled'"
        ).fetchall()
        assert len(scheduled) == 1 and scheduled[0]["status"] == "success"
        assert [
            row["track_id"] for row in db.get_confirmed_tracks(account_a, "cardA")
        ] == ["one", "two", "three"]
        assert db.read_schedule()["next_due"] > now[0]
    assert writes.count((account_a, "cardA")) == 1
    assert writes.count((account_b, "cardB")) == 1

    track_ids["P1"].append("five")
    snapshot["P1"] += 1
    fail["response"] = True
    lost, result = submit("sync")
    assert lost["status"] == "partial"
    assert result["cardA"]["outcome"] == "uncertain"
    with StateDB(settings.db_path) as db:
        assert len(db.unresolved(account_a, "cardA")) == 1
    restarted = Worker(settings, clock=lambda: now[0])
    worker = restarted
    recovered, result = submit("sync")
    assert recovered["status"] == "success"
    assert result["cardA"]["outcome"] == "unchanged"
    assert writes.count((account_a, "cardA")) == 2
    with StateDB(settings.db_path) as db:
        assert not db.unresolved(account_a, "cardA")
        assert [
            row["track_id"] for row in db.get_confirmed_tracks(account_a, "cardA")
        ] == ["one", "two", "five", "three"]
    # A reviewed plan cannot overwrite a subsequent remote edit, and its
    # one-use authorization cannot be submitted a second time.
    ledger[account_b, "cardB"]["title"] = "External edit"
    reviewed_preview, reviewed_cards = submit("preview")
    assert reviewed_preview["status"] == "success"
    review_id = json.loads(reviewed_cards["cardB"]["data"])["diff"]["review_id"]
    ledger[account_b, "cardB"]["title"] = "Later edit"
    before_review_writes = list(writes)
    apply = client.post(f"/reviews/{review_id}/apply", data={"confirm": "yes"})
    assert apply.status_code == 303
    worker.dispatch()
    with StateDB(settings.db_path) as db:
        applied = db.conn.execute(
            "SELECT outcome FROM run_cards WHERE run_id=? AND card_id='cardB'",
            (apply.location.rsplit("/", 1)[-1],),
        ).fetchone()
        assert applied["outcome"] == "blocked"
    assert writes == before_review_writes
    assert (
        client.post(f"/reviews/{review_id}/apply", data={"confirm": "yes"}).status_code
        == 409
    )
    # Return B to its confirmed state for the later account-isolation check.
    ledger[account_b, "cardB"]["title"] = "P3"
    expired_token = store.load(account_a)
    expired_token["expires_at"] = 0
    store.save(account_a, expired_token)
    from spot2yoto import tokens

    class RevokedResponse:
        status_code = 401

    monkeypatch.setattr(
        tokens.httpx, "post", lambda *_args, **_kwargs: RevokedResponse()
    )
    with StateDB(settings.db_path) as db:
        db.conn.execute(
            "INSERT INTO provider_settings(provider,client_id) VALUES('yoto','fake-client')"
        )
    expired, result = submit("sync")
    assert expired["status"] == "partial"
    assert result["cardB"]["outcome"] == "unchanged"
    with StateDB(settings.db_path) as db:
        account_result = db.conn.execute(
            "SELECT data FROM run_accounts WHERE run_id=? AND connection_id=?",
            (expired["id"], account_a),
        ).fetchone()
        assert json.loads(account_result[0])["error_code"] == "auth_required"
        assert (
            db.conn.execute(
                "SELECT status FROM connections WHERE id=?", (account_a,)
            ).fetchone()[0]
            == "reconnect_required"
        )
    assert client.get("/connections").status_code == 200
