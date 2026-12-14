"""Offline browser-to-worker journey across cards, scheduling and recovery."""

from __future__ import annotations

import copy
import json
import re
import time
import uuid
from types import SimpleNamespace

from spot2yoto import service, sync
from spot2yoto.config import Settings
from spot2yoto.exceptions import DownloadError, SpotifyError, UploadError, YotoAPIError
from spot2yoto.models import (
    SpotifyPlaylist,
    SpotifyTrack,
    YotoCard,
    YotoTranscodeResult,
)
from spot2yoto.state import StateDB
from spot2yoto.tokens import TokenStore
from spot2yoto.web import create_app, routes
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
    assert client.get("/songs").status_code == 404
    assert (
        client.post(
            "/cards/account/card/youtube",
            data={"track_id": "one", "youtube_url": "https://youtu.be/secondVid02"},
        ).status_code
        == 302
    )
    setup_page = client.get("/setup")
    assert setup_page.status_code == 200 and b"claim_code" not in setup_page.data
    assert setup_page.headers["Referrer-Policy"] == "same-origin"
    callback = client.get("/oauth/yoto/callback")
    assert callback.headers["Referrer-Policy"] == "no-referrer"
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

    spotify, yoto_account = (str(uuid.uuid4()) for _ in range(2))
    store = TokenStore(settings.credentials_dir)
    with StateDB(settings.db_path) as db:
        for ident, provider, label in (
            (spotify, "spotify", "Spotify"),
            (yoto_account, "yoto", "Yoto"),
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
        yoto_account: [
            YotoCard(
                card_id="cardA", title="A", description=f"{link('P1')} {link('P2')}"
            ),
            YotoCard(card_id="cardC", title="C", description="No playlist"),
            YotoCard(card_id="cardB", title="B", description=link("P3")),
        ],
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
    ledger[yoto_account, "cardA"]["content"]["chapters"] = [
        {"title": "Original chapter"}
    ]
    writes = []
    fail = {"source": False, "content": False, "download": False, "response": None}
    track_errors = {}
    download_attempts = []
    track_ids = {
        "P1": ["one", "two"],
        "P2": ["two", "three"],
        "P3": ["four", "six", "seven"],
    }
    snapshot = {"P1": 1, "P2": 1, "P3": 1}
    edit_on_recheck = 0

    def fetch(_sp, url):
        nonlocal edit_on_recheck
        name = url.rsplit("/", 1)[-1]
        if name == "P3" and edit_on_recheck:
            edit_on_recheck -= 1
            if not edit_on_recheck:
                ledger[yoto_account, "cardB"]["title"] = "Edit during sync"
        if name == "P2" and fail["source"]:
            error = SpotifyError("private Spotify response")
            error.status_code = 403
            raise error
        tracks = [
            SpotifyTrack(
                track_id=ident,
                name=ident,
                artist="Artist",
                duration_ms=60000,
                spotify_url="",
                position=i,
                album_image_url="https://example.test/icon"
                if ident == "badicon"
                else "",
            )
            for i, ident in enumerate(track_ids[name])
        ]
        return SpotifyPlaylist(
            playlist_id=name, name=name, snapshot_id=str(snapshot[name]), tracks=tracks
        )

    youtube_downloads = []

    def download(
        name,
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
        download_attempts.append(name)
        youtube_downloads.append((name, youtube_video_id))
        if track_errors.get(name) == "no_match" and youtube_video_id != "secondVid02":
            raise DownloadError.media_failure("video_unavailable")
        if on_youtube_match and not fail["download"]:
            on_youtube_match("firstVideo1")
        if (
            duration_ms is not None
            and approved_duration_ms != 93000
            and (fail["download"] == "duration" or track_errors.get(name) == "duration")
        ):
            error = DownloadError.media_failure(
                "duration_mismatch",
                duration_check={
                    "spotify_seconds": 60,
                    "downloaded_seconds": 93,
                    "tolerance_seconds": 30,
                },
            )
            error.youtube_video_id = youtube_video_id or "firstVideo1"
            raise error
        if fail["download"]:
            from spot2yoto.download import _process_error

            raise _process_error(
                "yt-dlp",
                1,
                b"ERROR: Sign in to confirm you're not a bot. https://example.test/?token=CANARY",
            )
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{name}.mp3"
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
            if card_id == "cardA" and fail["content"]:
                raise YotoAPIError("private Yoto response", status_code=403)
            return copy.deepcopy(ledger[self.account, card_id])

        def upload_display_icon(self, _url):
            if track_errors.get("badicon"):
                raise RuntimeError("private icon error")
            return "icon"

        def upload_track(self, path, **_kwargs):
            error = track_errors.get(path.stem)
            if error == "upload":
                raise UploadError("private upload error")
            return YotoTranscodeResult(
                upload_id="upload",
                transcoded_sha256="a" * 64,
                duration={"transcode": 91, "duration": 93}.get(error, 88),
                file_size=10,
                channels="stereo",
                format="mp3",
            )

        def update_content_body(self, card_id, body):
            writes.append((self.account, card_id))
            if fail["response"] == "before" and card_id == "cardA":
                fail["response"] = None
                raise TimeoutError("fake write not applied")
            readback = copy.deepcopy(body)
            chapters = readback["content"]["chapters"]
            for index, chapter in enumerate(chapters):
                chapter.update(ambient=None, availableFrom=None)
                chapter["tracks"][0]["ambient"] = None
                if index % 2 == 0:
                    chapter["duration"] += 1
                    chapter["tracks"][0]["duration"] += 1
            readback["metadata"]["media"]["duration"] = sum(
                chapter["duration"] for chapter in chapters
            )
            del readback["metadata"]["media"]["readableFileSize"]
            ledger[self.account, card_id] = readback
            if fail["response"] == "after" and card_id == "cardA":
                fail["response"] = None
                raise TimeoutError("fake response lost")
            return {"cardId": card_id}

    monkeypatch.setattr(service, "get_spotify_client", lambda _token: object())
    monkeypatch.setattr(service, "YotoClient", FakeYoto)
    monkeypatch.setattr(sync, "fetch_playlist", fetch)
    monkeypatch.setattr(sync, "download_track", download)
    now = [int(time.time())]
    monkeypatch.setattr(routes, "time", SimpleNamespace(time=lambda: now[0]))
    worker = Worker(settings, clock=lambda: now[0])

    def dispatch(run_id):
        worker.dispatch()
        assert client.get(f"/runs/{run_id}").status_code == 200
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

    def submit(mode, **target):
        now[0] += 1
        response = client.post("/runs", data={"mode": mode, **target})
        assert response.status_code == 303
        return dispatch(response.location.rsplit("/", 1)[-1])

    extra_yoto = str(uuid.uuid4())
    with StateDB(settings.db_path) as db:
        db.conn.execute(
            "INSERT INTO connections(id,provider,label,status) VALUES(?,'yoto','Yoto 2','connected')",
            (extra_yoto,),
        )
    blocked, results = submit("preview")
    assert blocked["status"] == "failed" and blocked["reason"] == "multiple_connections"
    assert not results
    settings_page = client.get("/settings").data
    assert b"Disconnect extra Yoto accounts" in settings_page
    assert b"Save &amp; connect Yoto" not in settings_page
    response = returning.post(
        f"/connections/{extra_yoto}/disconnect", data={"confirm": "yes"}
    )
    assert response.status_code == 303 and response.location == "/"
    assert b"Preview queued" in client.get("/").data
    with StateDB(settings.db_path) as db:
        preview_request = db.queued_run()
        assert preview_request.trigger == "connection"
    now[0] += 1
    preview, preview_cards = dispatch(preview_request.id)
    assert preview["status"] == "success"
    assert set(preview_cards) == {"cardA", "cardB"}
    assert not writes
    home = client.get("/").data
    card_path = f"/cards/{yoto_account}/cardA"
    assert b"data-active" not in home
    assert f'href="{card_path}"'.encode() in home
    assert b"2 playlists" in home
    assert b"Playlists and tracks" not in home
    card_page = client.get(card_path)
    assert card_page.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert b"https://open.spotify.com/playlist/P2" in card_page.data
    assert b"Original chapter" in card_page.data
    assert b"three - Artist" in card_page.data
    preview_page = client.get(f"/runs/{preview['id']}")
    assert preview_page.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    preview_panel, preview_log = preview_page.data.split(b'id="run-log-heading"', 1)
    assert preview_panel.count(b"data-save-url") == 6
    assert preview_panel.count(b'data-track-id="two"') == 1
    assert b"data-save-url" in preview_log
    assert (
        "frame-src https://www.youtube-nocookie.com"
        in preview_page.headers["Content-Security-Policy"]
    )
    first_diff = json.loads(preview_cards["cardA"]["data"])["diff"]
    assert first_diff["before_titles"] == ["Original chapter"]
    assert first_diff["before_track_ids"] == [None]
    assert first_diff["after_track_ids"] == ["one", "two", "three"]
    assert "review_id" not in first_diff
    preview_events = client.get(f"/runs/{preview['id']}/events").json["events"]
    discovery = next(
        event for event in preview_events if event["code"] == "account_discovered"
    )
    assert (
        "3 MYO cards found · 2 cards with Spotify playlist references · 2 selected"
        in discovery["message"]
    )
    assert not any(event["code"] == "card_staging" for event in preview_events)
    with StateDB(settings.db_path) as db:
        legacy_review = db.create_review({"operation": "sync"}, now[0] + 900)
        legacy_result = json.loads(preview_cards["cardA"]["data"])
        legacy_result["diff"]["review_id"] = legacy_review
        db.record_card(preview["id"], yoto_account, "cardA", "previewed", legacy_result)
    review_path = f"/reviews/{legacy_review}/apply"
    assert review_path.encode() not in client.get(f"/runs/{preview['id']}").data
    assert client.post(review_path, data={"confirm": "yes"}).status_code == 409

    for provider_error, expected, private in (
        ("content", "Yoto · Read card content", b"private Yoto response"),
        ("source", "Spotify · Read playlist", b"private Spotify response"),
    ):
        fail[provider_error] = True
        denied, results = submit("preview")
        fail[provider_error] = False
        assert denied["status"] == "partial"
        assert results["cardA"]["outcome"] == "failed"
        path = f"/runs/{denied['id']}"
        page = client.get(path).data
        assert b'aria-sort="ascending"' in page
        assert b'role="columnheader">Log level</th>' in page
        assert b'role="columnheader">Log message</th>' in page
        detail = f"{expected} · Permission denied (HTTP 403)"
        assert detail.encode() in page
        events = client.get(path + "/events")
        assert private not in page and private not in events.data
        card_error = next(
            event for event in events.json["events"] if event["severity"] == "error"
        )
        assert detail in card_error["message"]
        assert card_error["time"].endswith("UTC")
        assert not writes

    fail["download"] = True
    failed, results = submit("sync", account_id=yoto_account, card_id="cardA")
    fail["download"] = False
    assert failed["status"] == "failed"
    assert results["cardA"]["outcome"] == "failed"
    assert not writes
    failed_data = json.loads(results["cardA"]["data"])
    assert failed_data["diff"]["removed"] == ["Original chapter"]
    assert failed_data["diff"]["added"] == [
        "one - Artist",
        "two - Artist",
        "three - Artist",
    ]
    path = f"/runs/{failed['id']}"
    page, events = client.get(path), client.get(path + "/events")
    by_code = {event["code"]: event for event in events.json["events"]}
    skipped = [
        event for event in events.json["events"] if event["code"] == "track_skipped"
    ]
    assert len(skipped) == 3
    assert "1 selected for this run" in by_code["account_discovered"]["message"]
    assert "1 → 3 tracks" in by_code["card_planned"]["message"]
    staging = by_code["card_staging"]
    assert "3 tracks in the proposed card" in staging["message"]
    assert "0 already staged on Yoto · 3 to prepare and upload" in staging["notes"][0]
    diff_html = staging["track_diff_html"].encode()
    assert diff_html.strip() in page.data
    assert b'class="diff-removed"' in diff_html and b"Original chapter" in diff_html
    for title in failed_data["diff"]["added"]:
        assert title.encode() in diff_html
    assert (
        "Failed track “one - Artist” · yt-dlp exited with code 1"
        in by_code["card_finished"]["notes"][0]
    )
    finish_diff = by_code["card_finished"]["track_diff_html"]
    assert finish_diff.count("diff-outcome failed") == 5  # Three songs, removal, title.
    assert "diff-outcome success" not in finish_diff
    assert finish_diff.strip().encode() in page.data
    assert b"confirm it wasn" in page.data and b"View track diff" in page.data
    card_page = client.get(f"/cards/{yoto_account}/cardA").data
    assert b"Last comparison" in card_page and b"Side-by-side track diff" in card_page
    assert b"CANARY" not in page.data + events.data
    assert (
        "1 card processed · 0 succeeded · 1 needs attention"
        in by_code["account_finished"]["message"]
    )

    fail["download"] = "duration"
    failed, _ = submit("sync", account_id=yoto_account, card_id="cardA")
    fail["download"] = False
    path = f"/runs/{failed['id']}"
    expected_detail = (
        "Spotify 1:00 min · Downloaded 1:33 min · Difference 33 s · Allowed 30 s"
    )
    events = client.get(path + "/events").json["events"]
    finish = next(event for event in events if event["code"] == "card_finished")
    assert expected_detail in finish["notes"][0]
    assert expected_detail.encode() in client.get(path).data
    duration_reason = "Different duration · Spotify 1:00 min · YouTube 1:33 min"
    assert finish["track_diff_html"].count(duration_reason) == 3
    assert client.get(card_path).data.count(duration_reason.encode()) == 3

    # Older runs stored the failure details in individual skip events.
    with StateDB(settings.db_path) as db:
        db.conn.execute(
            """UPDATE run_cards SET data=json_remove(data,'$.diff.track_failures')
               WHERE run_id=?""",
            (failed["id"],),
        )
        db.conn.execute(
            """UPDATE run_events SET fields=json_remove(fields,'$.plan.track_failures')
               WHERE run_id=? AND code='card_finished'""",
            (failed["id"],),
        )
    assert client.get(card_path).data.count(duration_reason.encode()) == 3
    assert client.get(path).data.count(duration_reason.encode()) == 6
    later_events = client.get(f"{path}/events?after={finish['sequence'] - 1}").json[
        "events"
    ]
    assert later_events[0]["track_diff_html"].count(duration_reason) == 3
    assert not writes

    fail["source"] = True
    partial, results = submit("sync")
    assert partial["status"] == "partial"
    assert results["cardA"]["outcome"] == "failed"
    assert results["cardB"]["outcome"] == "updated"
    assert writes == [(yoto_account, "cardB")]
    with StateDB(settings.db_path) as db:
        assert db.get_confirmed_card(yoto_account, "cardA") is None
        assert db.get_confirmed_card(yoto_account, "cardB") is not None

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
        assert scheduled[0]["review_id"] is None
        assert [
            row["track_id"] for row in db.get_confirmed_tracks(yoto_account, "cardA")
        ] == ["one", "two", "three"]
        assert db.read_schedule()["next_due"] > now[0]
    assert writes.count((yoto_account, "cardA")) == 1
    assert writes.count((yoto_account, "cardB")) == 1

    track_ids["P1"].append("five")
    snapshot["P1"] += 1
    fail["response"] = "after"
    verified, result = submit("sync")
    assert verified["status"] == "success"
    assert result["cardA"]["outcome"] == "updated"
    verified_page = client.get(f"/runs/{verified['id']}").data
    assert b"diff-outcome success" in verified_page
    assert b"Unconfirmed" not in verified_page
    with StateDB(settings.db_path) as db:
        assert not db.unresolved(yoto_account, "cardA")
    restarted = Worker(settings, clock=lambda: now[0])
    worker = restarted
    recovered, result = submit("sync")
    assert recovered["status"] == "success"
    assert result["cardA"]["outcome"] == "unchanged"
    assert writes.count((yoto_account, "cardA")) == 2
    with StateDB(settings.db_path) as db:
        assert not db.unresolved(yoto_account, "cardA")
        assert [
            row["track_id"] for row in db.get_confirmed_tracks(yoto_account, "cardA")
        ] == ["one", "two", "five", "three"]
    # When a lost write left the card at its starting state, the next scheduled
    # run can prepare a fresh write and retain the prior journal entry.
    track_ids["P2"].append("eight")
    snapshot["P2"] += 1
    fail["response"] = "before"
    lost, result = submit("sync")
    assert lost["status"] == "failed"
    assert result["cardA"]["outcome"] == "uncertain"
    lost_page = client.get(f"/runs/{lost['id']}").data
    assert b"diff-outcome blocked" in lost_page and b"Unconfirmed" in lost_page
    assert b"diff-outcome success" not in lost_page
    with StateDB(settings.db_path) as db:
        pending = db.unresolved(yoto_account, "cardA")[0]
        now[0] = db.read_schedule()["next_due"]
    worker.dispatch()
    with StateDB(settings.db_path) as db:
        assert db.get_write(pending["id"])["status"] == "superseded"
        assert not db.unresolved(yoto_account, "cardA")
        assert [
            row["track_id"] for row in db.get_confirmed_tracks(yoto_account, "cardA")
        ] == ["one", "two", "five", "three", "eight"]

    # One card can publish successful songs even when several songs fail preparation.
    new_tracks = ["badlength", "nine", "badupload", "ten", "badtranscode", "badicon"]
    track_ids["P2"].extend(new_tracks)
    snapshot["P2"] += 1
    track_errors.update(
        badlength="no_match",
        badupload="upload",
        badtranscode="transcode",
        badicon="icon",
    )
    partial, results = submit("sync", account_id=yoto_account, card_id="cardA")
    assert partial["status"] == results["cardA"]["outcome"] == "partial"
    data = json.loads(results["cardA"]["data"])
    assert data["counts"] == {"tracks": 7, "skipped": 4}
    assert data["diff"]["added"] == [f"{name} - Artist" for name in new_tracks]
    assert data["diff"]["failed_positions"] == [5, 7, 9, 10]
    path = f"/runs/{partial['id']}"
    page = client.get(path).data
    assert b"Partial success" in page and b"7 synced" in page and b"4 skipped" in page
    events = client.get(path + "/events").json["events"]
    skipped = [event for event in events if event["code"] == "track_skipped"]
    assert [event["notes"][0].split("”")[0] for event in skipped] == [
        f"Failed track “{name} - Artist" for name in track_errors
    ]
    assert "Upload failed" in skipped[1]["message"]
    assert "Transcode failed" in skipped[2]["message"]
    assert b"private upload error" not in page
    finish = next(event for event in events if event["code"] == "card_finished")
    panel = page.split(b'aria-labelledby="run-log-heading"', 1)[0]
    reasons = {
        "badlength": b"YouTube reported that the selected video is unavailable or private.",
        "badupload": b"Audio upload failed",
        "badtranscode": b"Audio transcoding failed",
        "badicon": b"Artwork upload failed",
    }
    for comparison in (panel, finish["track_diff_html"].encode()):
        assert b"Proposed" in comparison
        cells = re.findall(rb'<td class="diff-added">(.*?)</td>', comparison, re.DOTALL)
        for name in new_tracks:
            cell = next(cell for cell in cells if f"{name} - Artist".encode() in cell)
            status = b"failed" if name in track_errors else b"success"
            assert b"diff-outcome " + status in cell
            if name in reasons:
                assert b'<p class="diff-failure">' + reasons[name] + b"</p>" in cell
            else:
                assert b"diff-failure" not in cell
    card_page = client.get(f"/cards/{yoto_account}/cardA").data
    assert b"diff-outcome failed" in card_page and b"badlength - Artist" in card_page
    live = ledger[yoto_account, "cardA"]["content"]["chapters"]
    assert [chapter["title"] for chapter in live] == [
        f"{name} - Artist"
        for name in ("one", "two", "five", "three", "eight", "nine", "ten")
    ]
    with StateDB(settings.db_path) as db:
        assert db.get_confirmed_card(yoto_account, "cardA")["input_fingerprint"] is None

    before_writes = list(writes)
    download_attempts.clear()
    retry, _ = submit("sync", account_id=yoto_account, card_id="cardA")
    assert retry["status"] == "partial" and writes == before_writes
    assert download_attempts == ["badlength", "badupload", "badtranscode"]

    save_link = f"/cards/{yoto_account}/cardA/youtube?run={partial['id']}"
    assert f'data-save-url="{save_link}" data-track-id="badlength"'.encode() in panel
    assert b'aria-label="Edit badlength - Artist"' in panel
    assert b"No saved video" in panel
    changed = client.post(
        save_link,
        data={"track_id": "badlength", "youtube_url": "https://youtu.be/secondVid02"},
    )
    assert changed.status_code == 303 and changed.location == path
    assert b"YouTube link saved" in client.get(path).data
    for name in ("badupload", "badtranscode", "badicon"):
        del track_errors[name]
    youtube_downloads.clear()
    recovered, results = submit("sync", account_id=yoto_account, card_id="cardA")
    assert recovered["status"] == "success" and results["cardA"]["outcome"] == "updated"
    assert ("badlength", "secondVid02") in youtube_downloads
    recovered_page = client.get(f"/runs/{recovered['id']}").data
    assert b"diff-outcome failed" not in recovered_page
    assert b'aria-label="Edit badlength - Artist"' in recovered_page
    with StateDB(settings.db_path) as db:
        tracks = db.get_confirmed_tracks(yoto_account, "cardA")
        assert [row["track_id"] for row in tracks] == [
            "one",
            "two",
            "five",
            "three",
            "eight",
            *new_tracks,
        ]
        assert [row["position"] for row in tracks] == list(range(len(tracks)))

    # A substantial playlist removal and an edit made before the run sync
    # automatically, while an edit during the run blocks that publication.
    ledger[yoto_account, "cardB"]["title"] = "External edit"
    track_ids["P3"] = ["four"]
    snapshot["P3"] += 1
    edit_on_recheck = 2
    before_writes = list(writes)
    _, result = submit("sync")
    blocked = json.loads(result["cardB"]["data"])
    assert blocked["error_code"] == "remote_changed"
    assert writes == before_writes
    assert ledger[yoto_account, "cardB"]["title"] == "Edit during sync"
    synced, result = submit("sync")
    assert synced["status"] == "success"
    assert result["cardB"]["outcome"] == "updated"
    synced_page = client.get(f"/runs/{synced['id']}").data
    assert b"diff-outcome success" in synced_page and b"Succeeded" in synced_page
    assert b"diff-outcome failed" not in synced_page
    with StateDB(settings.db_path) as db:
        assert [
            row["track_id"] for row in db.get_confirmed_tracks(yoto_account, "cardB")
        ] == ["four"]
    card_path = f"/cards/{yoto_account}/cardB"
    save_link = card_path + "/youtube"
    card_page = client.get(card_path).data
    assert (
        b'data-track-id="seven"' in card_page
    )  # A removed track is identified on the Before side.
    assert b"https://www.youtube.com/watch?v=firstVideo1" in card_page
    assert b'aria-label="Edit four - Artist"' in synced_page
    assert b'aria-label="Edit four - Artist"' in card_page
    events = client.get(f"/runs/{synced['id']}/events").json["events"]
    finished = next(
        event
        for event in events
        if event["code"] == "card_finished" and "track_diff_html" in event
    )
    event_save_link = f"/runs/{synced['id']}/events/{finished['sequence']}/youtube"
    assert f'data-save-url="{event_save_link}"' in finished["track_diff_html"]
    invalid = client.post(
        save_link,
        data={
            "track_id": "four",
            "youtube_url": "https://www.youtube.com.example.test/watch?v=secondVid02",
        },
        follow_redirects=True,
    )
    assert b"Enter a valid HTTPS link to a YouTube video." in invalid.data
    assert b"https://www.youtube.com/watch?v=firstVideo1" in invalid.data
    payload = {
        "track_id": "four",
        "youtube_url": "https://youtu.be/secondVid02?si=tracking",
    }
    assert (
        client.post(f"{save_link}?preview={synced['id']}", data=payload).status_code
        == 404
    )
    assert (
        client.post(save_link, data={**payload, "track_id": "one"}).status_code == 404
    )
    assert (
        client.post(event_save_link, data={**payload, "track_id": "one"}).status_code
        == 404
    )
    sequence = finished["sequence"]
    changed = client.post(
        event_save_link + f"?order=desc&after={sequence}",
        data={
            **payload,
            "youtube_url": "https://youtu.be/thirdVideo3",
            "diff_cell": f"diff-{synced['id']}-event-{finished['sequence']}-after-1",
        },
    )
    assert changed.status_code == 303
    cell = f"diff-{synced['id']}-event-{sequence}-after-1"
    assert (
        changed.location
        == f"/runs/{synced['id']}?order=desc&after={sequence}&focus={sequence}#{cell}"
    )
    edited = client.get(changed.location).data
    assert b"https://www.youtube.com/watch?v=thirdVideo3" in edited
    log_entry = edited.split(f'data-id="{finished["sequence"]}"'.encode(), 1)[1].split(
        b"</details>", 1
    )[0]
    assert b'<details class="log-tracks" open>' in log_entry
    assert (
        b"YouTube link saved."
        in log_entry.split(f'id="{cell}"'.encode(), 1)[1].split(b"</td>", 1)[0]
    )
    assert edited.count(b"YouTube link saved.") == 1
    changed = client.post(
        f"{save_link}?preview={preview['id']}",
        data=payload,
        follow_redirects=True,
    )
    assert b"YouTube link saved" in changed.data
    assert b"https://www.youtube.com/watch?v=secondVid02" in changed.data
    youtube_downloads.clear()
    _, result = submit("sync")
    assert result["cardA"]["outcome"] == "unchanged"
    assert result["cardB"]["outcome"] == "updated"
    assert youtube_downloads == [("four", "secondVid02")]
    _, result = submit("sync")
    assert result["cardB"]["outcome"] == "unchanged"
    pending = b"Replacement pending"
    with StateDB(settings.db_path) as db:
        db.conn.execute(
            """UPDATE confirmed_tracks SET data=json_remove(data,'$.youtube_override_id')
               WHERE connection_id=? AND card_id='cardB' AND track_id='four'""",
            (yoto_account,),
        )
    assert pending not in client.get(card_path).data

    # A track shared by two cards stays pending on each until that card uses the edit.
    track_ids["P1"].append("four")
    snapshot["P1"] += 1
    _, result = submit("sync", account_id=yoto_account, card_id="cardA")
    assert set(result) == {"cardA"} and result["cardA"]["outcome"] == "updated"
    changed = client.post(
        save_link, data={**payload, "youtube_url": "https://youtu.be/firstVideo1"}
    )
    assert changed.status_code == 303 and changed.location == card_path
    card_a_path = f"/cards/{yoto_account}/cardA"
    assert pending in client.get(card_path).data
    assert pending in client.get(card_a_path).data
    before_writes = len(writes)
    track_errors["four"] = "no_match"
    failed, result = submit("sync", account_id=yoto_account, card_id="cardB")
    assert failed["status"] == "failed" and set(result) == {"cardB"}
    assert pending in client.get(card_path).data
    del track_errors["four"]
    scoped, result = submit("sync", account_id=yoto_account, card_id="cardB")
    assert json.loads(scoped["target"]) == {
        "account_id": yoto_account,
        "card_id": "cardB",
    }
    assert set(result) == {"cardB"} and result["cardB"]["outcome"] == "updated"
    assert writes[before_writes:] == [(yoto_account, "cardB")]
    assert pending not in client.get(card_path).data
    assert pending in client.get(card_a_path).data

    # An automatic match needs approval. An explicit replacement skips the comparison.
    track_ids["P3"] = ["lengthtest"]
    snapshot["P3"] += 1
    track_errors["lengthtest"] = "duration"
    failed, result = submit("sync", account_id=yoto_account, card_id="cardB")
    assert result["cardB"]["outcome"] == "failed"
    duration_path = f"/runs/{failed['id']}/cards/{yoto_account}/cardB/duration"
    assert b"Allow different length" in client.get(card_path).data
    approval = {"position": "1", "video_id": "firstVideo1", "duration_ms": "999999"}
    assert (
        client.post(duration_path, data={**approval, "position": "9"}).status_code
        == 404
    )
    assert (
        client.post(
            duration_path, data={**approval, "video_id": "thirdVideo3"}
        ).status_code
        == 409
    )
    accepted = client.post(
        duration_path + "?back=card", data=approval, follow_redirects=True
    )
    assert b"Length difference allowed on future syncs" in accepted.data
    with StateDB(settings.db_path) as db:
        assert (
            db.get_youtube_matches(["lengthtest"])["lengthtest"]["duration_approval_ms"]
            == 93000
        )
    recovered, result = submit("sync", account_id=yoto_account, card_id="cardB")
    assert recovered["status"] == "success" and result["cardB"]["outcome"] == "updated"
    with StateDB(settings.db_path) as db:
        assert db.get_confirmed_tracks(yoto_account, "cardB")[0]["duration"] == 93
    _, result = submit("sync", account_id=yoto_account, card_id="cardB")
    assert result["cardB"]["outcome"] == "unchanged"
    assert (
        client.post(
            save_link,
            data={
                "track_id": "lengthtest",
                "youtube_url": "https://youtu.be/thirdVideo3",
            },
        ).status_code
        == 303
    )
    assert b"Allow different length" not in client.get(f"/runs/{failed['id']}").data
    assert client.post(duration_path, data=approval).status_code == 409
    _, result = submit("sync", account_id=yoto_account, card_id="cardB")
    assert result["cardB"]["outcome"] == "updated"
    with StateDB(settings.db_path) as db:
        track = db.get_confirmed_tracks(yoto_account, "cardB")[0]
        assert (track["youtube_override_id"], track["duration"]) == ("thirdVideo3", 93)
    snapshot["P3"] += 1
    youtube_downloads.clear()
    _, result = submit("sync", account_id=yoto_account, card_id="cardB")
    assert result["cardB"]["outcome"] == "updated" and not youtube_downloads
    del track_errors["lengthtest"]

    expired_token = store.load(yoto_account)
    expired_token["expires_at"] = 0
    store.save(yoto_account, expired_token)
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
    assert expired["status"] == "failed"
    assert not result
    with StateDB(settings.db_path) as db:
        account_result = db.conn.execute(
            "SELECT data FROM run_accounts WHERE run_id=? AND connection_id=?",
            (expired["id"], yoto_account),
        ).fetchone()
        assert json.loads(account_result[0])["error_code"] == "auth_required"
        assert (
            db.conn.execute(
                "SELECT status FROM connections WHERE id=?", (yoto_account,)
            ).fetchone()[0]
            == "reconnect_required"
        )
    assert client.get("/settings").status_code == 200
