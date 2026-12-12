import json
import sqlite3
import uuid

import pytest

from spot2yoto.contracts import RunRequest, RunResult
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
        assert db.conn.execute("PRAGMA user_version").fetchone()[0] == 1
    with sqlite3.connect(str(path) + ".v0.bak") as backup:
        assert (
            backup.execute("SELECT mapping_name FROM card_state").fetchone()[0] == "old"
        )
    with StateDB(path):
        pass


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
            "operation": "sync",
        }
        review = db.create_review(scope, 2000)
        reviewed = RunRequest(
            str(uuid.uuid4()),
            "manual",
            "sync",
            {"account_id": "a", "card_id": "c"},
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
