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


def test_claim_once_and_private_session(tmp_path):
    app, paths = make_app(tmp_path)
    code = secrets.token_urlsafe(32)
    (paths["setup_dir"] / "claim.txt").write_text(code)
    client = app.test_client()
    assert client.get("/").status_code == 302
    bad = client.post(
        "/setup",
        data={
            "claim_code": "wrong",
            "password": "long correct passphrase",
            "password_confirm": "long correct passphrase",
        },
    )
    assert bad.status_code == 200
    response = client.post(
        "/setup",
        data={
            "claim_code": code,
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


def test_recovery_file_cannot_reuse_claim(tmp_path):
    app, paths = make_app(tmp_path)
    code = secrets.token_urlsafe(32)
    (paths["setup_dir"] / "claim.txt").write_text(code)
    (paths["setup_dir"] / "recover.txt").write_text(code)
    client = app.test_client()
    data = {
        "claim_code": code,
        "password": "long correct passphrase",
        "password_confirm": "long correct passphrase",
    }
    assert client.post("/setup", data=data).status_code == 200
    client.post("/logout")
    recovery = client.post(
        "/recover",
        data={
            "recovery_code": code,
            "password": "new correct passphrase",
            "password_confirm": "new correct passphrase",
        },
    )
    assert recovery.status_code == 200
    assert (
        client.post("/login", data={"password": "new correct passphrase"}).status_code
        == 200
    )


def test_oauth_state_is_single_use_and_session_bound(tmp_path, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from spot2yoto.web import oauth_routes

    app, paths = make_app(tmp_path)
    code = secrets.token_urlsafe(32)
    (paths["setup_dir"] / "claim.txt").write_text(code)
    client = app.test_client()
    client.post(
        "/setup",
        data={
            "claim_code": code,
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

    app, paths = make_app(tmp_path)
    code = secrets.token_urlsafe(32)
    (paths["setup_dir"] / "claim.txt").write_text(code)
    client = app.test_client()
    client.post(
        "/setup",
        data={
            "claim_code": code,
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
    code = secrets.token_urlsafe(32)
    (paths["setup_dir"] / "claim.txt").write_text(code)
    client = app.test_client()
    headers = {"X-Forwarded-Host": "music.example.test", "X-Forwarded-Proto": "https"}
    setup = client.get("/setup", headers=headers)
    assert setup.status_code == 200
    token = (
        re.search(rb'name="csrf_token" value="([^"]+)"', setup.data).group(1).decode()
    )
    data = {
        "csrf_token": token,
        "claim_code": code,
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
    app, paths = make_app(tmp_path)
    code = secrets.token_urlsafe(32)
    (paths["setup_dir"] / "claim.txt").write_text(code)
    client = app.test_client()
    client.post(
        "/setup",
        data={
            "claim_code": code,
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


def test_invalid_setup_file_is_rejected(tmp_path):
    app, paths = make_app(tmp_path)
    (paths["setup_dir"] / "claim.txt").write_bytes(b"\xff\xfe")
    result = app.test_client().post(
        "/setup",
        data={
            "claim_code": "test",
            "password": "long correct passphrase",
            "password_confirm": "long correct passphrase",
        },
    )
    assert result.status_code == 200
    assert b"Setup could not be completed" in result.data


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
