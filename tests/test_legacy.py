"""Safe inspection and import of stopped legacy installations."""

import sqlite3

import pytest

from spot2yoto.config import Settings
from spot2yoto.legacy import import_legacy, inspect_legacy
from spot2yoto.locks import FileLock
from spot2yoto.state import StateDB


def settings_for(tmp_path):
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
    return Settings(**paths)


def make_legacy(settings):
    (settings.legacy_dir / "config.yaml").write_text(
        "spotify:\n  client_id: spotify-client\nyoto:\n  client_id: yoto-client\n"
    )
    (settings.legacy_dir / "tokens.json").write_text('{"access_token":"secret"}')
    with sqlite3.connect(settings.legacy_dir / "state.db") as conn:
        conn.execute(
            "CREATE TABLE card_state(mapping_name TEXT PRIMARY KEY, playlist_snapshot_id TEXT, last_synced_at TEXT)"
        )
        conn.execute(
            "CREATE TABLE sync_state(spotify_track_id TEXT, mapping_name TEXT, file_sha256 TEXT, transcoded_sha256 TEXT, position INTEGER)"
        )
        conn.execute(
            "CREATE TABLE media_cache(source_url TEXT, media_id TEXT, media_type TEXT)"
        )
        conn.execute("INSERT INTO card_state VALUES('old','snapshot','time')")


def test_inspect_and_import_archive_without_credentials(tmp_path):
    settings = settings_for(tmp_path)
    make_legacy(settings)
    with StateDB(settings.db_path) as db:
        inspection = inspect_legacy(settings, db)
        assert inspection == {"providers": ["spotify", "yoto"], "rows": 1, "tokens": 1}
        assert not (settings.data_dir / "legacy-v0.db.bak").exists()
        assert import_legacy(settings, db) == inspection
        assert dict(
            db.conn.execute(
                "SELECT provider,client_id FROM provider_settings"
            ).fetchall()
        ) == {"spotify": "spotify-client", "yoto": "yoto-client"}
        assert db.conn.execute("SELECT COUNT(*) FROM connections").fetchone()[0] == 0
        assert (
            db.conn.execute("SELECT COUNT(*) FROM confirmed_cards").fetchone()[0] == 0
        )
        assert not list(settings.credentials_dir.glob("*.json"))
        with pytest.raises(ValueError, match="already completed"):
            import_legacy(settings, db)
    with sqlite3.connect(settings.data_dir / "legacy-v0.db.bak") as archive:
        assert (
            archive.execute("SELECT mapping_name FROM card_state").fetchone()[0]
            == "old"
        )
    with sqlite3.connect(settings.legacy_dir / "state.db") as original:
        assert (
            original.execute("SELECT mapping_name FROM card_state").fetchone()[0]
            == "old"
        )


def test_import_refuses_nonfresh_and_busy(tmp_path):
    settings = settings_for(tmp_path)
    make_legacy(settings)
    with StateDB(settings.db_path) as db:
        with (
            FileLock(settings.data_dir / "sync.lock"),
            pytest.raises(ValueError, match="busy"),
        ):
            import_legacy(settings, db)
        db.conn.execute(
            "INSERT INTO connections(id,provider,label,status) VALUES('id','yoto','label','connected')"
        )
        with pytest.raises(ValueError, match="fresh installation"):
            import_legacy(settings, db)
        assert not (settings.data_dir / "legacy-v0.db.bak").exists()


def test_rejects_malformed_and_symlinked_source(tmp_path):
    settings = settings_for(tmp_path)
    make_legacy(settings)
    with StateDB(settings.db_path) as db:
        config = settings.legacy_dir / "config.yaml"
        config.write_text("spotify: [bad]\n")
        with pytest.raises(ValueError, match="configuration"):
            inspect_legacy(settings, db)
        config.unlink()
        config.symlink_to(settings.legacy_dir / "tokens.json")
        with pytest.raises(ValueError, match="file types"):
            import_legacy(settings, db)
        assert not (settings.data_dir / "legacy-v0.db.bak").exists()
