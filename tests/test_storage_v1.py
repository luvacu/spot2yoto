import json
import sqlite3
import uuid

import pytest

from spot2yoto.contracts import RunRequest, RunResult
from spot2yoto.migrations import VERSION
from spot2yoto.reporting import Reporter
from spot2yoto.state import StateDB


def request(mode="sync", target=None):
    return RunRequest(str(uuid.uuid4()), "manual", mode, target, 100)


def test_legacy_is_backed_up_and_never_assigned(tmp_path):
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE card_state(mapping_name TEXT PRIMARY KEY, playlist_snapshot_id TEXT, last_synced_at TEXT)"
        )
        conn.execute(
            "CREATE TABLE sync_state(spotify_track_id TEXT, mapping_name TEXT)"
        )
        conn.execute(
            "CREATE TABLE media_cache(source_url TEXT, media_id TEXT, media_type TEXT)"
        )
        conn.execute("INSERT INTO card_state VALUES('old','snap','then')")
    with StateDB(path) as db:
        assert db.get_confirmed_card("account", "old") is None
        assert (
            db.conn.execute("SELECT mapping_name FROM legacy_card_state").fetchone()[0]
            == "old"
        )
        assert db.conn.execute("PRAGMA user_version").fetchone()[0] == VERSION
    with sqlite3.connect(str(path) + ".v0.bak") as backup:
        assert (
            backup.execute("SELECT mapping_name FROM card_state").fetchone()[0] == "old"
        )
    with StateDB(path):
        pass


def test_v1_track_catalog_backfills_existing_songs(tmp_path):
    path = tmp_path / "state.db"
    with StateDB(path) as db:
        tracks = [
            {"track_id": "one", "position": 0, "title": "Song", "artist": "Artist"}
        ]
        write = db.prepare_write(
            "account",
            "card",
            None,
            "sync",
            {},
            {},
            {"tracks": tracks},
            "before",
            "after",
        )
        db.confirm_write(write)
        db.stage_media("account", "one", "mp3-v1", {})
        db.stage_media("account", "two", "mp3-v1", {})
        db.conn.execute("DROP TABLE track_duration_approvals")
        db.conn.execute("DROP TABLE spotify_tracks")
        db.conn.execute("PRAGMA user_version=1")

    with StateDB(path) as db:
        assert db.get_confirmed_tracks("account", "card") == tracks
        tracked = db.conn.execute(
            "SELECT track_id,title,artist,youtube_video_id FROM spotify_tracks"
        )
        assert {tuple(row) for row in tracked} == {
            ("one", "Song", "Artist", None),
            ("two", "", "", None),
        }
        assert db.conn.execute("PRAGMA user_version").fetchone()[0] == VERSION


def test_v2_upgrade_keeps_matches_and_adds_video_specific_approvals(tmp_path):
    path = tmp_path / "state.db"
    with StateDB(path) as db:
        db.conn.execute(
            "INSERT INTO spotify_tracks VALUES('one','Song','Artist','firstVideo1',NULL)"
        )
        db.conn.execute(
            "INSERT INTO spotify_tracks VALUES('two','Other song','Artist','firstVideo1',NULL)"
        )
        db.conn.execute("DROP TABLE track_duration_approvals")
        db.conn.execute("PRAGMA user_version=2")

    with StateDB(path) as db:
        assert (
            db.get_youtube_matches(["one"])["one"]["youtube_video_id"] == "firstVideo1"
        )
        assert db.approve_track_duration("one", "firstVideo1", 623000)
        assert db.get_youtube_matches(["one"])["one"]["duration_approval_ms"] == 623000
        assert db.get_youtube_matches(["two"])["two"]["duration_approval_ms"] is None
        assert db.update_youtube_link("one", "secondVid02")
        assert not db.approve_track_duration("one", "firstVideo1", 123000)
        assert not db.approve_track_duration("one", "secondVid02", 123000)
        assert db.get_youtube_matches(["one"])["one"]["duration_approval_ms"] is None


def test_unknown_and_newer_database_rejected(tmp_path):
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE unknown(id INTEGER)")
    with pytest.raises(RuntimeError):
        StateDB(path)
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA user_version=999")
    with pytest.raises(RuntimeError):
        StateDB(path)


def test_journal_atomic_and_account_isolation(tmp_path):
    with StateDB(tmp_path / "state.db") as db:
        state = {
            "input_fingerprint": "input",
            "tracks": [{"track_id": "a", "position": 0}],
        }
        write = db.prepare_write(
            "one", "same", None, "sync", {}, {"title": "x"}, state, "before", "after"
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.prepare_write(
                "one", "same", None, "sync", {}, {}, state, "before", "after"
            )
        db.mark_write(write, "unconfirmed")
        assert (
            db.prepare_write(
                "one",
                "same",
                None,
                "sync",
                {},
                {},
                state,
                "different",
                "after",
                supersedes=write,
            )
            is None
        )
        with pytest.raises(ValueError, match="size limit"):
            db.prepare_write(
                "one",
                "same",
                None,
                "sync",
                {},
                {"title": "a" * 2_000_000},
                state,
                "before",
                "after",
                supersedes=write,
            )
        assert db.get_write(write)["status"] == "prepared"
        db.confirm_write(write)
        assert db.get_confirmed_tracks("one", "same") == state["tracks"]
        assert db.get_confirmed_card("two", "same") is None
        assert not db.unresolved()
        assert db.get_recovery_versions("one", "same")[0]["id"] == write


def test_queue_schedule_and_review_are_durable(tmp_path):
    path = tmp_path / "state.db"
    with StateDB(path) as db:
        assert db.update_schedule(True, 7, 0, 100)
        assert not db.update_schedule(False, 7, 0, 101)
        first = request()
        assert db.enqueue_or_get(first) == (first.id, True, False)
        assert db.enqueue_or_get(request()) == (first.id, False, False)
        claimed, revision = db.claim_next(100 + 7 * 3600 * 3)
        assert claimed.id == first.id and revision == 1
        assert db.read_schedule()["next_due"] == 100 + 7 * 3600 * 4
        assert db.finish(first.id, RunResult("success"), 1000)
        db.conn.execute("INSERT INTO admin VALUES(1,'hash','recovery',1,'claim')")
        db.conn.execute(
            "INSERT INTO connections(id,provider,label,status) VALUES('a','yoto','a','connected')"
        )
        db.conn.execute(
            "INSERT INTO connections(id,provider,label,status) VALUES('s','spotify','s','connected')"
        )
        scope = {
            **db.review_context("a"),
            "account_id": "a",
            "card_id": "c",
            "operation": "restore",
            "backup_id": "backup",
        }
        review = db.create_review(scope, 2000)
        reviewed = RunRequest(
            str(uuid.uuid4()),
            "manual",
            "restore",
            {"account_id": "a", "card_id": "c", "backup_id": "backup"},
            1001,
            review,
        )
        assert db.enqueue_reviewed(reviewed, 1001)[1]
        assert db.get_review(review)["consumed"] == 1
    with StateDB(path) as db:
        assert db.queued_run().id == reviewed.id


def test_reporting_discards_sensitive_fields_and_bounds_events(tmp_path):
    with StateDB(tmp_path / "state.db") as db:
        run = request()
        db.enqueue_or_get(run)
        reporter = Reporter(db, run.id)
        reporter.emit(
            "download_failed",
            "error",
            error_code="download_failed",
            reason="secret?token=CANARY",
            raw="CANARY",
        )
        for _ in range(1001):
            reporter.emit("progress", "info", count=1)
        rows = db.conn.execute("SELECT * FROM run_events ORDER BY sequence").fetchall()
        assert len(rows) == 1000 and rows[-1]["code"] == "events_truncated"
        assert "CANARY" not in json.dumps([dict(row) for row in rows])


def test_large_card_keeps_failure_reasons_in_storage_and_bounds_the_log(tmp_path):
    with StateDB(tmp_path / "state.db") as db:
        run = request()
        db.enqueue_or_get(run)
        titles = [
            f"Track {index:05} from a large Spotify playlist - Artist"
            for index in range(10_000)
        ]
        reason = {
            "download": {
                "detail": "duration_mismatch",
                "duration_check": {
                    "spotify_seconds": 99,
                    "downloaded_seconds": 623,
                    "tolerance_seconds": 30,
                },
            }
        }
        diff = {
            "before_titles": [],
            "after_titles": titles,
            "added": titles,
            "removed": [],
            "after_track_ids": [f"{index:022}" for index in range(len(titles))],
            "failed_positions": list(range(len(titles))),
            "track_failures": {str(index): reason for index in range(len(titles))},
        }
        db.record_card(run.id, "account", "card", "failed", {"diff": diff})
        stored = db.conn.execute("SELECT data FROM run_cards").fetchone()[0]
        assert len(stored.encode()) > 2_000_000
        assert json.loads(stored)["diff"]["track_failures"]["9999"] == reason

        Reporter(db, run.id).emit(
            "card_finished", "error", "account", "card", plan=diff
        )
        fields = json.loads(
            db.conn.execute("SELECT fields FROM run_events").fetchone()[0]
        )
        assert sorted(map(int, fields["plan"]["track_failures"])) == list(range(100))
        assert fields["plan"]["track_failures"]["99"] == reason


def _legacy(path):
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE card_state(mapping_name TEXT PRIMARY KEY, playlist_snapshot_id TEXT, last_synced_at TEXT)"
        )
        conn.execute(
            "CREATE TABLE sync_state(spotify_track_id TEXT, mapping_name TEXT)"
        )
        conn.execute(
            "CREATE TABLE media_cache(source_url TEXT, media_id TEXT, media_type TEXT)"
        )
        conn.execute("INSERT INTO card_state VALUES('old','snap','then')")


def test_failed_migration_rolls_back_and_retries(tmp_path, monkeypatch):
    from spot2yoto import migrations

    path = tmp_path / "state.db"
    _legacy(path)
    original = migrations.SCHEMA
    monkeypatch.setattr(migrations, "SCHEMA", [*original, "invalid SQL"])
    with pytest.raises(sqlite3.OperationalError):
        StateDB(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert (
            conn.execute("SELECT mapping_name FROM card_state").fetchone()[0] == "old"
        )
    monkeypatch.setattr(migrations, "SCHEMA", original)
    with StateDB(path) as db:
        assert (
            db.conn.execute("SELECT mapping_name FROM legacy_card_state").fetchone()[0]
            == "old"
        )


def test_failed_backup_never_changes_original(tmp_path, monkeypatch):
    from spot2yoto import migrations

    path = tmp_path / "state.db"
    _legacy(path)

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(migrations.os, "replace", fail)
    with pytest.raises(OSError):
        StateDB(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        assert (
            conn.execute("SELECT mapping_name FROM card_state").fetchone()[0] == "old"
        )
    assert not list(tmp_path.glob(".state-backup-*"))


def test_invalid_legacy_and_fake_current_schema_rejected(tmp_path):
    path = tmp_path / "state.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE card_state(unexpected TEXT)")
        conn.execute(
            "CREATE TABLE sync_state(spotify_track_id TEXT, mapping_name TEXT)"
        )
        conn.execute(
            "CREATE TABLE media_cache(source_url TEXT, media_id TEXT, media_type TEXT)"
        )
    with pytest.raises(RuntimeError, match="legacy"):
        StateDB(path)
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA user_version=1")
    with pytest.raises(RuntimeError, match="schema"):
        StateDB(path)


def test_artwork_and_cooldowns_are_scoped(tmp_path):
    with StateDB(tmp_path / "state.db") as db:
        db.stage_artwork("one", "cover", "source", "cover-id")
        db.stage_artwork("one", "icon", "source", "icon-id")
        assert db.get_artwork("one", "cover", "source") == "cover-id"
        assert db.get_artwork("one", "icon", "source") == "icon-id"
        assert db.get_artwork("two", "cover", "source") is None
        db.set_cooldown("spotify", 1234)
        assert db.get_cooldown("spotify") == 1234
        assert db.get_cooldown("yoto") is None


def test_recovery_versions_preserve_creation_order_with_equal_timestamps(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("spot2yoto.state.time.time", lambda: 10000000)
    with StateDB(tmp_path / "state.db") as db:
        writes = []
        for number in range(7):
            write = db.prepare_write(
                "account",
                "card",
                None,
                "sync",
                {},
                {"number": number},
                {"tracks": []},
                "before",
                str(number),
            )
            db.confirm_write(write)
            writes.append(write)
        assert [
            row["id"] for row in db.get_recovery_versions("account", "card")
        ] == writes[-1:-6:-1]
        db.prune(10000000)
        assert [
            row["id"] for row in db.get_recovery_versions("account", "card")
        ] == writes[-1:-6:-1]
        assert db.conn.execute("SELECT COUNT(*) FROM card_writes").fetchone()[0] == 5


def test_database_is_private_on_creation(tmp_path):
    path = tmp_path / "state.db"
    with StateDB(path):
        assert path.stat().st_mode & 0o777 == 0o600
