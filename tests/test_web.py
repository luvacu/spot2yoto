"""Offline checks for browser bootstrap and session controls."""

import secrets

from spot2yoto.config import Settings
from spot2yoto.web import create_app


def make_app(tmp_path):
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
    app = create_app(Settings(**paths))
    app.config.update(
        TESTING=True, WTF_CSRF_ENABLED=False, SERVER_NAME="127.0.0.1:8080"
    )
    return app, paths


def test_setup_once_and_private_session(tmp_path):
    app, paths = make_app(tmp_path)
    paths["setup_dir"].rmdir()
    client = app.test_client()
    assert client.get("/").status_code == 302
    bad = client.post(
        "/setup",
        data={
            "password": "long correct passphrase",
            "password_confirm": "different passphrase",
        },
    )
    assert bad.status_code == 200
    from spot2yoto.state import StateDB

    with StateDB(app.extensions["spot2yoto_settings"].db_path) as db:
        assert db.conn.execute("SELECT COUNT(*) FROM admin").fetchone()[0] == 0
    response = client.post(
        "/setup",
        data={
            "password": "long correct passphrase",
            "password_confirm": "long correct passphrase",
        },
    )
    assert response.status_code == 200
    assert client.get("/setup").status_code == 404
    assert client.post("/logout").status_code == 303
    assert client.get("/status").status_code == 401
    assert client.post("/login", data={"password": "wrong"}).status_code == 200
    assert (
        client.post("/login", data={"password": "long correct passphrase"}).status_code
        == 303
    )
    assert client.get("/status").status_code == 200
    for path in ("/", "/connections", "/schedule", "/runs", "/settings/security"):
        assert client.get(path).status_code == 200
    assert (
        client.post("/logout", headers={"Origin": "https://evil.example"}).status_code
        == 403
    )


def test_recovery_file_cannot_reuse_legacy_claim(tmp_path):
    from spot2yoto.state import StateDB
    from spot2yoto.web import _digest

    app, paths = make_app(tmp_path)
    client = app.test_client()
    password = {
        "password": "long correct passphrase",
        "password_confirm": "long correct passphrase",
    }
    assert client.post("/setup", data=password).status_code == 200
    code = secrets.token_urlsafe(32)
    (paths["setup_dir"] / "recover.txt").write_text(code)
    with StateDB(app.extensions["spot2yoto_settings"].db_path) as db:
        db.conn.execute("UPDATE admin SET claim_digest=? WHERE id=1", (_digest(code),))
    client.post("/logout")
    client.post(
        "/recover",
        data={
            "recovery_code": code,
            "password": "new correct passphrase",
            "password_confirm": "new correct passphrase",
        },
    )
    assert (
        client.post("/login", data={"password": "new correct passphrase"}).status_code
        == 200
    )
    assert (
        client.post("/login", data={"password": "long correct passphrase"}).status_code
        == 303
    )


def test_recovery_code_and_optional_recovery_file(tmp_path):
    import re

    app, paths = make_app(tmp_path)
    client = app.test_client()
    first = client.post(
        "/setup",
        data={
            "password": "long correct passphrase",
            "password_confirm": "long correct passphrase",
        },
    )
    recovery_code = (
        re.search(rb'<code class="secret">([^<]+)</code>', first.data).group(1).decode()
    )
    client.post("/logout")
    new = {
        "recovery_code": recovery_code,
        "password": "new correct passphrase",
        "password_confirm": "new correct passphrase",
    }
    assert b'class="secret"' in client.post("/recover", data=new).data
    assert b"Recovery could not be completed" in client.post("/recover", data=new).data
    file_code = secrets.token_urlsafe(32)
    (paths["setup_dir"] / "recover.txt").write_text(file_code)
    newer = {
        "recovery_code": file_code,
        "password": "another correct passphrase",
        "password_confirm": "another correct passphrase",
    }
    assert b'class="secret"' in client.post("/recover", data=newer).data
    assert (
        b"Recovery could not be completed" in client.post("/recover", data=newer).data
    )


def test_concurrent_setup_creates_one_admin(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from werkzeug.security import check_password_hash

    from spot2yoto.state import StateDB

    app, _ = make_app(tmp_path)
    barrier = Barrier(2)

    def create(password):
        with app.test_client() as client:
            barrier.wait()
            return client.post(
                "/setup", data={"password": password, "password_confirm": password}
            ).status_code

    passwords = ["first long passphrase", "second long passphrase"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(create, passwords))
    assert sorted(statuses) == [200, 404]
    with StateDB(app.extensions["spot2yoto_settings"].db_path) as db:
        rows = db.conn.execute(
            "SELECT password_hash, claim_digest FROM admin"
        ).fetchall()
        assert len(rows) == 1 and rows[0]["claim_digest"] == ""
        assert (
            sum(
                check_password_hash(rows[0]["password_hash"], value)
                for value in passwords
            )
            == 1
        )
    assert (
        app.test_client()
        .post(
            "/setup",
            data={
                "password": "third long passphrase",
                "password_confirm": "third long passphrase",
            },
        )
        .status_code
        == 404
    )


def test_oauth_state_is_single_use_and_session_bound(tmp_path, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from spot2yoto.web import oauth_routes

    app, paths = make_app(tmp_path)
    client = app.test_client()
    client.post(
        "/setup",
        data={
            "password": "long correct passphrase",
            "password_confirm": "long correct passphrase",
        },
    )
    assert (
        client.post(
            "/connections/settings",
            data={"provider": "yoto", "client_id": "fakeclient"},
        ).status_code
        == 303
    )
    start = client.post("/connections/yoto/start", data={"label": "Family"})
    assert start.status_code == 303
    state = parse_qs(urlsplit(start.location).query)["state"][0]

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def fetch_token(self, *args, **kwargs):
            return {
                "access_token": "fake-access",
                "refresh_token": "fake-refresh",
                "expires_in": 3600,
                "scope": "user:content:manage offline_access",
            }

    monkeypatch.setattr(oauth_routes, "OAuth2Client", FakeClient)
    result = client.get(
        "/oauth/yoto/callback", query_string={"state": state, "code": "fake-code"}
    )
    assert result.status_code == 303
    assert (
        client.get(
            "/oauth/yoto/callback", query_string={"state": state, "code": "fake-code"}
        ).status_code
        == 400
    )
    from spot2yoto.state import StateDB

    with StateDB(app.extensions["spot2yoto_settings"].db_path) as db:
        row = db.conn.execute("SELECT id, label FROM connections").fetchone()
        assert row["label"] == "Family"
        path = paths["credentials_dir"] / (row["id"] + ".json")
        assert path.stat().st_mode & 0o777 == 0o600
        assert "fake-refresh" in path.read_text()


def test_denied_oauth_consumes_state_without_creating_connection(tmp_path):
    from urllib.parse import parse_qs, urlsplit

    from spot2yoto.state import StateDB

    app, _ = make_app(tmp_path)
    client = app.test_client()
    client.post(
        "/setup",
        data={
            "password": "long correct passphrase",
            "password_confirm": "long correct passphrase",
        },
    )
    client.post(
        "/connections/settings", data={"provider": "spotify", "client_id": "client"}
    )
    start = client.post("/connections/spotify/start", data={"label": "Family"})
    state = parse_qs(urlsplit(start.location).query)["state"][0]
    assert (
        client.get(
            "/oauth/spotify/callback",
            query_string={"state": state, "error": "access_denied"},
        ).status_code
        == 303
    )
    assert (
        client.get(
            "/oauth/spotify/callback", query_string={"state": state, "code": "replay"}
        ).status_code
        == 400
    )
    with StateDB(app.extensions["spot2yoto_settings"].db_path) as db:
        assert db.conn.execute("SELECT count(*) FROM connections").fetchone()[0] == 0


def test_https_proxy_csrf_host_origin_and_session_expiry(tmp_path):
    import re
    from datetime import timedelta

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
    app = create_app(
        Settings(
            **paths, public_base_url="https://music.example.test", trusted_proxy=True
        )
    )
    app.config.update(TESTING=True)
    client = app.test_client()
    headers = {"X-Forwarded-Host": "music.example.test", "X-Forwarded-Proto": "https"}
    setup = client.get("/setup", headers=headers)
    assert setup.status_code == 200
    token = (
        re.search(rb'name="csrf_token" value="([^"]+)"', setup.data).group(1).decode()
    )
    data = {
        "csrf_token": token,
        "password": "long correct passphrase",
        "password_confirm": "long correct passphrase",
    }
    assert (
        client.post(
            "/setup", data=data, headers={**headers, "Origin": "https://evil.example"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/setup",
            data={**data, "csrf_token": "wrong"},
            headers={**headers, "Origin": "https://music.example.test"},
        ).status_code
        == 400
    )
    result = client.post(
        "/setup", data=data, headers={**headers, "Origin": "https://music.example.test"}
    )
    assert result.status_code == 200
    assert "Secure" in result.headers["Set-Cookie"]
    assert (
        client.get(
            "/", headers={**headers, "X-Forwarded-Host": "evil.example"}
        ).status_code
        == 400
    )
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(seconds=-1)
    assert client.get("/status", headers=headers).status_code == 401
    redirect = client.get(
        "/oauth/yoto/callback?code=secret-code&state=secret-state", headers=headers
    )
    assert redirect.status_code == 302
    assert "secret" not in redirect.location


def test_stale_schedule_and_security_rate_limit(tmp_path):
    app, _ = make_app(tmp_path)
    client = app.test_client()
    client.post(
        "/setup",
        data={
            "password": "long correct passphrase",
            "password_confirm": "long correct passphrase",
        },
    )
    form = {"enabled": "on", "interval_hours": "6", "revision": "0"}
    assert client.post("/schedule", data=form).status_code == 303
    assert client.post("/schedule", data=form).status_code == 409
    for _ in range(10):
        assert (
            client.post(
                "/settings/security", data={"current_password": "wrong"}
            ).status_code
            == 200
        )
    assert (
        client.post(
            "/settings/security", data={"current_password": "wrong"}
        ).status_code
        == 429
    )


def test_localhost_redirect_is_narrow_and_canonical(tmp_path):
    app, _ = make_app(tmp_path)
    client = app.test_client()
    for method in ("GET", "HEAD"):
        response = client.open(
            "/?secret=discard", method=method, base_url="http://localhost:8080"
        )
        assert response.status_code == 302
        assert response.headers["Location"] == "http://127.0.0.1:8080/"
    for path in ("/setup", "/oauth/yoto/callback", "/health/ready"):
        assert client.get(path, base_url="http://localhost:8080").status_code == 400
    assert client.post("/", base_url="http://localhost:8080").status_code == 400
    assert client.get("/", base_url="http://localhost:8081").status_code == 400
    assert (
        client.get("/health/ready", base_url="http://localhost:8081").status_code == 400
    )
    assert client.get("/", base_url="http://evil.example:8080").status_code == 400
    assert client.get("/", base_url="http://127.0.0.1:8080").status_code == 302


def test_localhost_redirect_disabled_for_https_and_proxy(tmp_path):
    for name, origin, proxy in (
        ("https", "https://music.example.test", False),
        ("proxy", "http://127.0.0.1:8080", True),
    ):
        base = tmp_path / name
        base.mkdir()
        paths = {
            key: base / key
            for key in (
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
        app = create_app(Settings(**paths, public_base_url=origin, trusted_proxy=proxy))
        app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
        assert (
            app.test_client().get("/", base_url="http://localhost:8080").status_code
            == 400
        )


def test_password_flows_accept_one_character_and_reject_empty_or_mismatch(tmp_path):
    import re

    from werkzeug.security import check_password_hash

    from spot2yoto.state import StateDB

    app, _ = make_app(tmp_path)
    client = app.test_client()
    assert b"minlength" not in client.get("/setup").data
    for password, confirm in (("", ""), ("a", "b")):
        response = client.post(
            "/setup", data={"password": password, "password_confirm": confirm}
        )
        assert b'class="secret"' not in response.data
        with StateDB(app.extensions["spot2yoto_settings"].db_path) as db:
            assert db.conn.execute("SELECT COUNT(*) FROM admin").fetchone()[0] == 0
    setup = client.post("/setup", data={"password": "a", "password_confirm": "a"})
    recovery = (
        re.search(rb'<code class="secret">([^<]+)</code>', setup.data).group(1).decode()
    )
    assert b"minlength" not in client.get("/settings/security").data
    for password, confirm in (("", ""), ("b", "c")):
        client.post(
            "/settings/security",
            data={
                "action": "password",
                "current_password": "a",
                "password": password,
                "password_confirm": confirm,
            },
        )
        with StateDB(app.extensions["spot2yoto_settings"].db_path) as db:
            assert check_password_hash(
                db.conn.execute("SELECT password_hash FROM admin").fetchone()[0], "a"
            )
    changed = client.post(
        "/settings/security",
        data={
            "action": "password",
            "current_password": "a",
            "password": "b",
            "password_confirm": "b",
        },
    )
    assert changed.status_code == 303
    assert client.post("/login", data={"password": "b"}).status_code == 303
    client.post("/logout")
    assert b"minlength" not in client.get("/recover").data
    for password, confirm in (("", ""), ("c", "d")):
        failed = client.post(
            "/recover",
            data={
                "recovery_code": recovery,
                "password": password,
                "password_confirm": confirm,
            },
        )
        assert b'class="secret"' not in failed.data
    recovered = client.post(
        "/recover",
        data={"recovery_code": recovery, "password": "c", "password_confirm": "c"},
    )
    assert b'class="secret"' in recovered.data
    assert client.post("/login", data={"password": "c"}).status_code == 303
