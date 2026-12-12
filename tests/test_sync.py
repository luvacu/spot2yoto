"""Offline safety invariants for playlist planning and recovery."""

from types import SimpleNamespace

import pytest

from spot2yoto.exceptions import SpotifyError
from spot2yoto.manifest import remote_fingerprint, source_fingerprint
from spot2yoto.models import SpotifyPlaylist, SpotifyTrack
from spot2yoto.recovery import reconcile_card
from spot2yoto.spotify import fetch_playlist
from spot2yoto.sync import _merge, parse_links


def track(id):
    return SpotifyTrack(
        track_id=id, name=id, artist="A", duration_ms=1000, spotify_url="", position=0
    )


def playlist(id, tracks):
    return SpotifyPlaylist(
        playlist_id=id, name=id, snapshot_id="snapshot", tracks=tracks
    )


def test_links_are_ordered_and_reject_malformed_references():
    urls, bad = parse_links(
        "https://open.spotify.com/playlist/A?si=1, https://open.spotify.com/playlist/B. https://open.spotify.com/playlist/A https://open.spotify.com/playlist/bad%20id"
    )
    assert urls == [
        "https://open.spotify.com/playlist/A",
        "https://open.spotify.com/playlist/B",
    ]
    assert bad


def test_order_changes_fingerprint_and_dedup():
    a, b = (
        playlist("A", [track("A"), track("B")]),
        playlist("B", [track("B"), track("C")]),
    )
    first, second = _merge([a, b]), _merge([b, a])
    assert [t.track_id for t in first] == ["A", "B", "C"]
    assert [t.track_id for t in second] == ["B", "C", "A"]
    assert source_fingerprint([a, b], first) != source_fingerprint([b, a], second)


def test_null_item_blocks_playlist():
    data = {
        "name": "x",
        "snapshot_id": "s",
        "tracks": {"items": [{"track": None}], "total": 1},
    }
    sp = SimpleNamespace(playlist=lambda *args, **kwargs: data)
    with pytest.raises(SpotifyError):
        fetch_playlist(sp, "https://open.spotify.com/playlist/A")


def test_recovery_confirms_intended_without_reposting():
    card = {"title": "x", "content": {"chapters": []}, "metadata": {}}

    class DB:
        def __init__(self):
            self.confirmed = []

        def unresolved(self, *args):
            return [
                {
                    "id": "w",
                    "intended_hash": remote_fingerprint(card),
                    "before_hash": "other",
                }
            ]

        def confirm_write(self, id):
            self.confirmed.append(id)

    db = DB()
    assert reconcile_card(
        db, SimpleNamespace(get_content=lambda _: card), "account", "card"
    )
    assert db.confirmed == ["w"]


def test_failed_playlist_cannot_publish_or_commit(monkeypatch, tmp_path):
    from spot2yoto import sync
    from spot2yoto.contracts import RunRequest
    from spot2yoto.models import YotoCard

    class DB:
        def __init__(self):
            self.writes = []

        def get_cooldown(self, *args):
            return None

        def list_discoveries(self, *args):
            return []

        def record_discovery(self, *args):
            pass

        def unresolved(self, *args):
            return []

        def prepare_write(self, *args):
            self.writes.append(args)

    class Yoto:
        def __init__(self):
            self.posts = []

        def list_myo_cards(self):
            return [
                YotoCard(
                    card_id="card",
                    title="old",
                    description="https://open.spotify.com/playlist/A https://open.spotify.com/playlist/B",
                )
            ]

        def update_content_body(self, *args):
            self.posts.append(args)

    def fetch(sp, url):
        if url.endswith("B"):
            raise SpotifyError("unavailable")
        return playlist("A", [track("A")])

    monkeypatch.setattr(sync, "fetch_playlist", fetch)
    db, yoto = DB(), Yoto()
    results = sync.sync_account(
        db,
        RunRequest("run", "manual", "sync", None, 0),
        None,
        lambda: False,
        "account",
        object(),
        yoto,
        SimpleNamespace(cache_dir=tmp_path),
    )
    assert results[0].outcome == "failed"
    assert not db.writes and not yoto.posts


def test_preview_never_stages_or_publishes(monkeypatch):
    from spot2yoto import sync
    from spot2yoto.contracts import RunRequest
    from spot2yoto.models import YotoCard

    desc = "https://open.spotify.com/playlist/A"

    class DB:
        def get_cooldown(self, *args):
            return None

        def list_discoveries(self, *args):
            return []

        def record_discovery(self, *args):
            pass

        def unresolved(self, *args):
            return []

        def get_confirmed_card(self, *args):
            return None

        def get_confirmed_tracks(self, *args):
            return []

        def stage_media(self, *args):
            pytest.fail("preview staged media")

        def prepare_write(self, *args):
            pytest.fail("preview prepared a write")

    class Yoto:
        def list_myo_cards(self):
            return [YotoCard(card_id="card", title="old", description=desc)]

        def get_content(self, card):
            return {
                "title": "old",
                "content": {"chapters": []},
                "metadata": {"description": desc},
            }

        def update_content_body(self, *args):
            pytest.fail("preview published")

    monkeypatch.setattr(
        sync, "fetch_playlist", lambda *args: playlist("A", [track("A")])
    )
    result = sync.sync_account(
        DB(),
        RunRequest("run", "manual", "preview", None, 0),
        None,
        lambda: False,
        "account",
        object(),
        Yoto(),
        SimpleNamespace(),
    )
    assert result[0].outcome == "previewed"


def test_restore_requires_verified_media_and_bound_review():
    from spot2yoto.contracts import RunRequest
    from spot2yoto.models import YotoCard
    from spot2yoto.sync import _restore

    before = {"title": "before", "content": {"chapters": []}, "metadata": {}}
    intended = {
        "title": "backup",
        "content": {
            "chapters": [{"title": "song", "tracks": [{"trackUrl": "yoto:#sha"}]}]
        },
        "metadata": {},
    }
    backup = {
        "status": "confirmed",
        "connection_id": "account",
        "card_id": "card",
        "intended": intended,
        "intended_hash": remote_fingerprint(intended),
        "local_state": {
            "tracks": [
                {
                    "track_id": "A",
                    "position": 0,
                    "upload_id": "u",
                    "transcoded_sha256": "sha",
                    "duration": 1,
                    "file_size": 10,
                    "channels": "mono",
                    "format": "mp3",
                }
            ]
        },
    }

    class DB:
        review = None

        def get_write(self, id):
            return backup

        def review_context(self, id):
            return {"connection_generation": 1}

        def create_review(self, scope, expiry):
            self.review = {"scope": scope, "expires_at": expiry, "consumed": 1}
            return "r"

        def get_review(self, id):
            return self.review

        def prepare_write(self, *args):
            self.prepared = args
            return "w"

        def confirm_write(self, id):
            self.confirmed = id

    class Yoto:
        content = before

        def get_content(self, id):
            return self.content

        def poll_transcode(self, *a, **k):
            return SimpleNamespace(
                transcoded_sha256="sha",
                duration=1,
                file_size=10,
                channels="mono",
                format="mp3",
            )

        def update_content_body(self, id, body):
            self.content = body
            return {"cardId": id}

    db, yoto = DB(), Yoto()
    target = {"account_id": "account", "card_id": "card", "backup_id": "backup"}
    card = YotoCard(card_id="card")
    preview = _restore(
        db,
        RunRequest("preview", "manual", "preview", target, 0),
        "account",
        card,
        yoto,
        lambda: False,
    )
    assert preview.outcome == "previewed" and preview.diff["review_id"] == "r"
    restored = _restore(
        db,
        RunRequest("restore", "manual", "restore", target, 0, "r"),
        "account",
        card,
        yoto,
        lambda: False,
    )
    assert restored.outcome == "restored" and db.confirmed == "w"
    assert db.prepared[6]["restore_hold"] is True


def test_restore_rejects_unavailable_media():
    from spot2yoto.contracts import RunRequest
    from spot2yoto.models import YotoCard
    from spot2yoto.sync import _restore

    intended = {
        "title": "backup",
        "content": {
            "chapters": [{"title": "song", "tracks": [{"trackUrl": "yoto:#sha"}]}]
        },
        "metadata": {},
    }
    backup = {
        "status": "confirmed",
        "connection_id": "a",
        "card_id": "c",
        "intended": intended,
        "intended_hash": remote_fingerprint(intended),
        "local_state": {"tracks": [{"track_id": "t"}]},
    }
    db = SimpleNamespace(get_write=lambda _: backup)
    yoto = SimpleNamespace(get_content=lambda _: intended)
    result = _restore(
        db,
        RunRequest("r", "manual", "restore", {"backup_id": "b"}, 0),
        "a",
        YotoCard(card_id="c"),
        yoto,
        lambda: False,
    )
    assert result.error_code == "restore_unavailable"


@pytest.mark.parametrize(
    ("response_id", "outcome"), [("card", "updated"), ("other", "uncertain")]
)
def test_publish_occurs_only_after_journal_and_complete_staging(
    monkeypatch, tmp_path, response_id, outcome
):
    from spot2yoto import sync
    from spot2yoto.contracts import RunRequest
    from spot2yoto.models import YotoCard

    desc = "https://open.spotify.com/playlist/A"
    media = {
        "upload_id": "upload",
        "transcoded_sha256": "a" * 64,
        "file_sha256": "b" * 64,
        "duration": 1,
        "file_size": 10,
        "channels": "mono",
        "format": "mp3",
    }
    events = []

    class DB:
        def get_cooldown(self, *args):
            return None

        def list_discoveries(self, *args):
            return []

        def record_discovery(self, *args):
            pass

        def unresolved(self, *args):
            return []

        def get_confirmed_card(self, *args):
            return None

        def get_confirmed_tracks(self, *args):
            return []

        def get_staged_audio(self, *args):
            return media

        def stage_media(self, *args):
            events.append("stage")

        def prepare_write(self, *args):
            events.append("journal")
            return "write"

        def confirm_write(self, *args):
            events.append("confirm")

    class Yoto:
        def __init__(self):
            self.content = {
                "title": "before",
                "content": {"chapters": []},
                "metadata": {"description": desc},
            }

        def list_myo_cards(self):
            return [YotoCard(card_id="card", description=desc)]

        def get_content(self, *args):
            return self.content

        def update_content_body(self, id, body):
            events.append("publish")
            self.content = body
            return {"cardId": response_id}

    monkeypatch.setattr(
        sync, "fetch_playlist", lambda *args: playlist("A", [track("A")])
    )
    settings = SimpleNamespace(
        cache_dir=tmp_path,
        track_max_bytes=1024,
        cache_max_bytes=1024,
        sync=SimpleNamespace(transcode_poll_interval=2, transcode_poll_max_attempts=60),
    )
    result = sync.sync_account(
        DB(),
        RunRequest("run", "manual", "sync", None, 0),
        None,
        lambda: False,
        "account",
        object(),
        Yoto(),
        settings,
    )
    assert result[0].outcome == outcome
    assert events == (
        ["stage", "journal", "publish", "confirm"]
        if outcome == "updated"
        else ["stage", "journal", "publish"]
    )


def test_spotify_cooldown_prevents_requests(monkeypatch, tmp_path):
    import time

    from spot2yoto import sync
    from spot2yoto.contracts import RunRequest
    from spot2yoto.models import YotoCard

    class DB:
        def get_cooldown(self, provider):
            return int(time.time()) + 600 if provider == "spotify" else None

        def list_discoveries(self, *args):
            return []

        def record_discovery(self, *args):
            pass

        def unresolved(self, *args):
            return []

    class Yoto:
        def list_myo_cards(self):
            return [
                YotoCard(
                    card_id="card", description="https://open.spotify.com/playlist/A"
                )
            ]

    monkeypatch.setattr(
        sync, "fetch_playlist", lambda *args: pytest.fail("cooldown was ignored")
    )
    result = sync.sync_account(
        DB(),
        RunRequest("run", "manual", "sync", None, 0),
        None,
        lambda: False,
        "account",
        object(),
        Yoto(),
        SimpleNamespace(cache_dir=tmp_path),
    )
    assert result[0].error_code == "rate_limited"


def test_disappeared_link_is_recorded_without_a_write(tmp_path):
    from spot2yoto import sync
    from spot2yoto.contracts import RunRequest
    from spot2yoto.models import YotoCard

    class DB:
        def __init__(self):
            self.discovery = []

        def get_cooldown(self, *args):
            return None

        def list_discoveries(self, *args):
            return [{"card_id": "card", "playlist_ids": ["A"]}]

        def record_discovery(self, *args):
            self.discovery.append(args)

    class Yoto:
        def list_myo_cards(self):
            return [YotoCard(card_id="card", title="Card", description="No links")]

    db = DB()
    result = sync.sync_account(
        db,
        RunRequest("run", "manual", "preview", None, 0),
        None,
        lambda: False,
        "account",
        object(),
        Yoto(),
        SimpleNamespace(cache_dir=tmp_path),
    )
    assert result == []
    assert db.discovery[0][3] == []
