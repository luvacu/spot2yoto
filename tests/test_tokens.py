"""Credential persistence and refresh use isolated temporary storage."""

import time
import uuid

from spot2yoto.config import Settings
from spot2yoto.state import StateDB
from spot2yoto.tokens import Credentials


def test_refresh_retains_omitted_refresh_token(tmp_path, monkeypatch):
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
    cid = str(uuid.uuid4())
    with StateDB(settings.db_path) as db:
        db.conn.execute(
            "INSERT INTO connections(id,provider,label,status) VALUES(?,?,?,?)",
            (cid, "yoto", "Family", "connected"),
        )
        db.conn.execute(
            "INSERT INTO provider_settings(provider,client_id) VALUES(?,?)",
            ("yoto", "client"),
        )
        credentials = Credentials(settings, db)
        credentials.store.save(
            cid,
            {
                "provider": "yoto",
                "generation": 1,
                "access_token": "old",
                "refresh_token": "keep-me",
                "expires_at": 0,
            },
        )

        class Response:
            status_code = 200

            def raise_for_status(self):
                pass

            def json(self):
                return {"access_token": "new", "expires_in": 3600}

        monkeypatch.setattr("spot2yoto.tokens.httpx.post", lambda *a, **k: Response())
        assert credentials.access_token(cid) == "new"
        assert credentials.store.load(cid)["refresh_token"] == "keep-me"
        assert credentials.store.load(cid)["expires_at"] > time.time()
        assert (
            settings.credentials_dir / f"{cid}.json"
        ).stat().st_mode & 0o777 == 0o600


def test_concurrent_expired_refresh_runs_once(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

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
    cid = str(uuid.uuid4())
    with StateDB(settings.db_path) as db:
        db.conn.execute(
            "INSERT INTO connections(id,provider,label,status) VALUES(?,?,?,?)",
            (cid, "yoto", "Family", "connected"),
        )
        db.conn.execute(
            "INSERT INTO provider_settings(provider,client_id) VALUES(?,?)",
            ("yoto", "client"),
        )
        Credentials(settings, db).store.save(
            cid,
            {
                "provider": "yoto",
                "generation": 1,
                "access_token": "old",
                "refresh_token": "old-refresh",
                "expires_at": 0,
            },
        )
    calls = []

    class Response:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {
                "access_token": "new",
                "refresh_token": "rotated",
                "expires_in": 3600,
            }

    def post(*args, **kwargs):
        calls.append(1)
        time.sleep(0.05)
        return Response()

    monkeypatch.setattr("spot2yoto.tokens.httpx.post", post)
    barrier = threading.Barrier(2)

    def refresh():
        with StateDB(settings.db_path) as db:
            barrier.wait()
            return Credentials(settings, db).access_token(cid)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda _: refresh(), range(2))) == ["new", "new"]
    assert len(calls) == 1
    with StateDB(settings.db_path) as db:
        assert Credentials(settings, db).store.load(cid)["refresh_token"] == "rotated"


def test_rate_limit_is_persisted_without_leaking_body(tmp_path, monkeypatch):
    import pytest

    from spot2yoto.exceptions import AuthError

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
    cid = str(uuid.uuid4())
    with StateDB(settings.db_path) as db:
        db.conn.execute(
            "INSERT INTO connections(id,provider,label,status) VALUES(?,?,?,?)",
            (cid, "yoto", "Family", "connected"),
        )
        db.conn.execute(
            "INSERT INTO provider_settings(provider,client_id) VALUES(?,?)",
            ("yoto", "client"),
        )
        credentials = Credentials(settings, db)
        credentials.store.save(
            cid,
            {
                "provider": "yoto",
                "generation": 1,
                "access_token": "old",
                "refresh_token": "secret",
                "expires_at": 0,
            },
        )

        class Response:
            status_code = 429

            @property
            def headers(self):
                return {"Retry-After": "120"}

        monkeypatch.setattr("spot2yoto.tokens.httpx.post", lambda *a, **k: Response())
        with pytest.raises(AuthError, match="rate limited") as error:
            credentials.access_token(cid)
        assert "secret" not in str(error.value)
        assert (
            db.conn.execute(
                "SELECT cooldown_until FROM provider_settings WHERE provider='yoto'"
            ).fetchone()[0]
            > time.time()
        )


def test_reconcile_removes_interrupted_and_disconnected_files(tmp_path):
    from spot2yoto.tokens import reconcile_credentials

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
    orphan, disconnected, active = (str(uuid.uuid4()) for _ in range(3))
    with StateDB(settings.db_path) as db:
        db.conn.execute(
            "INSERT INTO connections(id,provider,label,status) VALUES(?,?,?,?)",
            (disconnected, "yoto", "Old", "disconnected"),
        )
        db.conn.execute(
            "INSERT INTO connections(id,provider,label,status) VALUES(?,?,?,?)",
            (active, "yoto", "Active", "connected"),
        )
        store = Credentials(settings, db).store
        for cid in (orphan, disconnected, active):
            store.save(cid, {"access_token": "secret"})
        assert reconcile_credentials(settings, db)
        assert not (settings.credentials_dir / f"{orphan}.json").exists()
        assert not (settings.credentials_dir / f"{disconnected}.json").exists()
        assert (settings.credentials_dir / f"{active}.json").exists()
