"""Offline checks for browser bootstrap and session controls."""

from spot2yoto.config import Settings
from spot2yoto.web import create_app
from spot2yoto.web.presentation import track_comparison


def test_track_comparison_aligns_duplicates_and_reordered_tracks():
    comparison = track_comparison(
        {
            "before_titles": ["Intro", "Moved", "Chorus", "Chorus", "Outro"],
            "after_titles": ["Intro", "Chorus", "Chorus", "Moved", "New", "Outro"],
        }
    )
    assert comparison["rows"] == [
        (False, (1, "Intro"), (1, "Intro")),
        (True, (2, "Moved"), None),
        (False, (3, "Chorus"), (2, "Chorus")),
        (False, (4, "Chorus"), (3, "Chorus")),
        (True, None, (4, "Moved")),
        (True, None, (5, "New")),
        (False, (5, "Outro"), (6, "Outro")),
    ]


def test_track_comparison_keeps_outcomes_on_the_proposed_track_positions():
    changes = {
        "before_title": "Original",
        "after_title": "Renamed",
        "before_titles": ["Moved", "Chorus", "Chorus", "Remove"],
        "after_titles": ["Chorus", "Chorus", "Moved"],
        "removed": ["Remove"],
        "failed_positions": [1, 2],
        "track_failures": {
            "1": {"error_code": "upload_failed", "step": "upload_audio"},
            "2": {"error_code": "transcode_failed"},
        },
    }

    comparison = track_comparison(changes, "partial")
    assert comparison["after_label"] == "Proposed"
    assert comparison["after_outcomes"] == {1: "succeeded", 2: "failed", 3: "failed"}
    assert comparison["after_failure_reasons"] == {
        2: "Audio upload failed",
        3: "Audio transcoding failed",
    }
    assert comparison["before_outcomes"] == {4: "succeeded"}
    assert comparison["title_outcome"] == "succeeded"

    uncertain = track_comparison(changes, "uncertain")
    assert uncertain["after_outcomes"] == {1: "unconfirmed", 2: "failed", 3: "failed"}
    assert uncertain["before_outcomes"] == {4: "unconfirmed"}
    assert uncertain["title_outcome"] == "unconfirmed"

    assert track_comparison(changes)["after_outcomes"] == {}
    del changes["failed_positions"]
    assert track_comparison(changes, "partial")["after_outcomes"] == {}


def make_app(tmp_path):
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
    app = create_app(Settings(**paths))
    app.config.update(
        TESTING=True, WTF_CSRF_ENABLED=False, SERVER_NAME="127.0.0.1:8080"
    )
    return app, paths


def test_setup_once_and_private_session(tmp_path):
    app, _ = make_app(tmp_path)
    client = app.test_client()
    assert client.get("/").status_code == 302
    assert client.get("/settings").status_code == 302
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
    assert response.status_code == 303 and response.location.endswith("/")
    assert client.get("/setup").status_code == 404
    assert client.post("/logout").status_code == 303
    assert client.get("/status").status_code == 401
    assert client.post("/login", data={"password": "wrong"}).status_code == 200
    assert (
        client.post("/login", data={"password": "long correct passphrase"}).status_code
        == 303
    )
    assert client.get("/status").status_code == 200
    for path in ("/", "/runs", "/settings"):
        assert client.get(path).status_code == 200
    for path, section in (
        ("/connections", "connections"),
        ("/schedule", "schedule"),
        ("/settings/security", "security"),
    ):
        response = client.get(path)
        assert response.status_code == 302
        assert response.location == f"/settings#{section}"
    assert client.get("/settings/import").status_code == 404
    assert client.post("/settings/import", data={"confirm": "yes"}).status_code == 404
    assert (
        client.post("/logout", headers={"Origin": "https://evil.example"}).status_code
        == 403
    )


def test_existing_admin_is_preserved_and_recovery_unavailable(tmp_path):
    from werkzeug.security import generate_password_hash

    from spot2yoto.state import StateDB

    app, _ = make_app(tmp_path)
    with StateDB(app.extensions["spot2yoto_settings"].db_path) as db:
        db.conn.execute(
            "INSERT INTO admin VALUES(1,?,?,1,?)",
            (generate_password_hash("existing"), "legacy-recovery", "legacy-claim"),
        )
    client = app.test_client()
    assert client.get("/setup").status_code == 404
    assert (
        client.post(
            "/setup", data={"password": "new", "password_confirm": "new"}
        ).status_code
        == 404
    )
    assert client.get("/recover").status_code == 404
    assert (
        client.post(
            "/recover",
            data={
                "recovery_code": "legacy-recovery",
                "password": "new",
                "password_confirm": "new",
            },
        ).status_code
        == 404
    )
    assert client.post("/login", data={"password": "existing"}).status_code == 303
    assert b"recovery" not in client.get("/settings").data.lower()
    with StateDB(app.extensions["spot2yoto_settings"].db_path) as db:
        row = db.conn.execute(
            "SELECT recovery_digest, claim_digest FROM admin"
        ).fetchone()
        assert (row["recovery_digest"], row["claim_digest"]) == (
            "legacy-recovery",
            "legacy-claim",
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
    assert sorted(statuses) == [303, 404]
    with StateDB(app.extensions["spot2yoto_settings"].db_path) as db:
        rows = db.conn.execute(
            "SELECT password_hash, recovery_digest, claim_digest FROM admin"
        ).fetchall()
        assert (
            len(rows) == 1
            and rows[0]["claim_digest"] == ""
            and rows[0]["recovery_digest"] == ""
        )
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
    start = client.post(
        "/connections/settings",
        data={"provider": "yoto", "client_id": "fakeclient"},
    )
    assert start.status_code == 303
    target = urlsplit(start.location)
    assert target.netloc == "login.yotoplay.com"
    query = parse_qs(target.query)
    assert query["client_id"] == ["fakeclient"]
    state = query["state"][0]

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
                "scope": "user:content:view user:content:manage offline_access",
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
        assert row["label"] == "Yoto"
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
    start = client.post(
        "/connections/settings", data={"provider": "spotify", "client_id": "client"}
    )
    assert start.status_code == 303
    target = urlsplit(start.location)
    assert target.netloc == "accounts.spotify.com"
    state = parse_qs(target.query)["state"][0]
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
        assert (
            db.conn.execute("SELECT client_id FROM provider_settings").fetchone()[0]
            == "client"
        )


def test_https_proxy_csrf_host_origin_and_session_expiry(tmp_path):
    import re
    from datetime import timedelta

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
    assert result.status_code == 303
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
    saved = client.post("/schedule", data=form)
    assert saved.status_code == 303 and saved.location == "/settings#schedule"
    assert client.post("/schedule", data=form).status_code == 409
    for _ in range(10):
        failed = client.post("/settings/security", data={"current_password": "wrong"})
        assert failed.status_code == 303 and failed.location == "/settings"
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
    from werkzeug.security import check_password_hash

    from spot2yoto.state import StateDB

    app, _ = make_app(tmp_path)
    client = app.test_client()
    assert b"minlength" not in client.get("/setup").data
    for password, confirm in (("", ""), ("a", "b")):
        response = client.post(
            "/setup", data={"password": password, "password_confirm": confirm}
        )
        assert response.status_code == 200
        assert (
            b"Enter a password of up to 1024 characters and repeat it exactly."
            in response.data
        )
        with StateDB(app.extensions["spot2yoto_settings"].db_path) as db:
            assert db.conn.execute("SELECT COUNT(*) FROM admin").fetchone()[0] == 0
    setup = client.post("/setup", data={"password": "a", "password_confirm": "a"})
    assert setup.status_code == 303 and setup.location.endswith("/")
    assert b"minlength" not in client.get("/settings").data
    for password, confirm in (("", ""), ("b", "c")):
        client.post(
            "/settings/security",
            data={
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
            "current_password": "a",
            "password": "b",
            "password_confirm": "b",
        },
    )
    assert changed.status_code == 303 and changed.location == "/login"
    assert client.get("/settings").status_code == 302
    assert client.post("/login", data={"password": "b"}).status_code == 303
    client.post("/logout")
    assert client.get("/recover").status_code == 404


def test_single_connection_per_provider_reconnect_and_disconnect(tmp_path, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from spot2yoto.contracts import RunResult
    from spot2yoto.state import StateDB
    from spot2yoto.web import oauth_routes

    def fetch_token(self, url, **kwargs):
        scope = (
            "playlist-read-private playlist-read-collaborative"
            if "spotify" in url
            else "user:content:view user:content:manage offline_access"
        )
        return {
            "access_token": "fake",
            "refresh_token": "fake-refresh",
            "expires_in": 3600,
            "scope": scope,
        }

    monkeypatch.setattr(oauth_routes.OAuth2Client, "fetch_token", fetch_token)
    app, _ = make_app(tmp_path)
    browser = app.test_client()
    browser.post("/setup", data={"password": "a", "password_confirm": "a"})
    page = browser.get("/settings")
    assert b'name="label"' not in page.data and b"Account label" not in page.data
    for instruction in (
        b"https://developer.spotify.com/dashboard",
        b"https://dashboard.yoto.dev/",
        b"Redirect URIs",
        b"Allowed Callback URLs",
        b"user:content:manage",
        b"user:content:view",
        b"offline_access",
    ):
        assert instruction in page.data
    for provider in ("spotify", "yoto"):
        assert f"http://127.0.0.1:8080/oauth/{provider}/callback".encode() in page.data

    def save(provider, client=browser):
        return client.post(
            "/connections/settings",
            data={"provider": provider, "client_id": "fixture"},
        )

    def finish_connection(provider, start, client=browser, destination="/"):
        assert start.status_code == 303
        query = parse_qs(urlsplit(start.location).query)
        if provider == "yoto":
            assert "user:content:view" in query["scope"][0].split()
        response = client.get(
            f"/oauth/{provider}/callback",
            query_string={"state": query["state"][0], "code": "fixture"},
        )
        assert response.status_code == 303 and response.location == destination

    other_browser = app.test_client()
    assert other_browser.post("/login", data={"password": "a"}).status_code == 303
    yoto_start = save("yoto")
    competing_start = save("yoto", other_browser)
    finish_connection("yoto", yoto_start, destination="/settings")
    finish_connection("yoto", competing_start, other_browser, destination="/settings")
    assert (
        b"Authorization could not be completed." in other_browser.get("/settings").data
    )
    db_path = app.extensions["spot2yoto_settings"].db_path
    with StateDB(db_path) as db:
        assert db.queued_run() is None
    finish_connection("spotify", save("spotify"))
    assert b"Preview queued" in browser.get("/").data
    with StateDB(db_path) as db:
        initial_preview = db.queued_run()
        assert (
            initial_preview.trigger,
            initial_preview.mode,
            initial_preview.target,
        ) == (
            "connection",
            "preview",
            None,
        )
        rows = [
            dict(row)
            for row in db.conn.execute(
                "SELECT id,provider,label FROM connections WHERE status='connected' ORDER BY provider,label"
            )
        ]
    assert [(row["provider"], row["label"]) for row in rows] == [
        ("spotify", "Spotify"),
        ("yoto", "Yoto"),
    ]
    first_yoto = rows[-1]["id"]
    finish_connection("yoto", save("yoto"))
    finish_connection("spotify", save("spotify"))
    with StateDB(app.extensions["spot2yoto_settings"].db_path) as db:
        active = db.conn.execute(
            "SELECT id, provider, label FROM connections WHERE status='connected' ORDER BY provider"
        ).fetchall()
        assert [(row["provider"], row["label"]) for row in active] == [
            ("spotify", "Spotify"),
            ("yoto", "Yoto"),
        ]
        assert active[0]["id"] != rows[0]["id"]
        old_yoto = active[1]["id"]
        assert old_yoto != first_yoto
    finish_connection(
        "yoto",
        browser.post("/connections/yoto/start", data={"connection_id": old_yoto}),
    )
    with StateDB(db_path) as db:
        assert db.queued_run() == initial_preview
        assert db.claim(initial_preview.id, initial_preview.requested_at)
        assert db.finish(initial_preview.id, RunResult("success"))
        (current,) = db.conn.execute(
            "SELECT id FROM connections WHERE provider='yoto' AND status='connected'"
        ).fetchall()
        connection_id = current["id"]
        assert connection_id != old_yoto

    page = browser.get("/settings").data
    assert b'name="label"' not in page
    assert b">Connect Spotify<" not in page and b">Connect Yoto<" not in page
    endpoint = f"/connections/{connection_id}/disconnect"
    assert browser.post(endpoint).status_code == 400
    assert browser.post(endpoint, data={"confirm": "Yoto"}).status_code == 400
    with browser.session_transaction() as session:
        session["recent_auth"] = 0
    old_form = browser.post(
        "/settings/security", data={"action": "reauthenticate", "current_password": "a"}
    )
    assert old_form.status_code == 303 and old_form.location == "/settings"
    new_client_id = {"provider": "yoto", "client_id": "updated", "confirm": "yes"}
    expired_id = browser.post("/connections/settings", data=new_client_id)
    assert expired_id.status_code == 303 and expired_id.location == "/login"
    expired = browser.post(endpoint, data={"confirm": "yes"})
    assert expired.status_code == 303 and expired.location == "/login"
    with StateDB(app.extensions["spot2yoto_settings"].db_path) as db:
        assert (
            db.conn.execute(
                "SELECT status FROM connections WHERE id=?", (connection_id,)
            ).fetchone()[0]
            == "connected"
        )
    assert browser.post("/login", data={"password": "a"}).status_code == 303
    unconfirmed = browser.post(
        "/connections/settings", data={"provider": "yoto", "client_id": "updated"}
    )
    assert unconfirmed.location == "/settings#connections"
    manual = browser.post("/runs", data={"mode": "sync"})
    assert manual.status_code == 303
    saved = browser.post("/connections/settings", data=new_client_id)
    assert saved.status_code == 303
    target = urlsplit(saved.location)
    assert target.netloc == "login.yotoplay.com"
    assert parse_qs(target.query)["client_id"] == ["updated"]
    with StateDB(db_path) as db:
        manual_run = db.queued_run()
        assert manual_run.mode == "sync"
        assert b"after the current run" not in browser.get("/").data
        assert (
            db.conn.execute(
                "SELECT status FROM connections WHERE id=?", (connection_id,)
            ).fetchone()[0]
            == "reconnect_required"
        )
        assert (
            db.conn.execute(
                "SELECT client_id FROM provider_settings WHERE provider='yoto'"
            ).fetchone()[0]
            == "updated"
        )
    finish_connection("yoto", saved)
    assert b"after the current run" in browser.get("/").data
    with StateDB(db_path) as db:
        assert db.queued_run() == manual_run
        assert db.claim(manual_run.id, manual_run.requested_at)
        assert db.finish(manual_run.id, RunResult("success"))
        preview = db.queued_run()
        assert preview.mode == "preview" and preview.id != initial_preview.id
        assert db.claim(preview.id, preview.requested_at)
        (active,) = db.conn.execute(
            "SELECT id, label FROM connections WHERE provider='yoto' AND status != 'disconnected'"
        ).fetchall()
        assert active["id"] != connection_id and active["label"] == "Yoto"
    assert b"Checking your Yoto cards and Spotify playlists in the background." in (
        browser.get("/").data
    )
    with StateDB(db_path) as db:
        assert db.finish(preview.id, RunResult("success"))
    assert b"data-active" not in browser.get("/").data
    disconnected = browser.post(
        f"/connections/{active['id']}/disconnect", data={"confirm": "yes"}
    )
    assert disconnected.status_code == 303 and disconnected.location == "/settings"
    with StateDB(app.extensions["spot2yoto_settings"].db_path) as db:
        assert (
            db.conn.execute(
                "SELECT 1 FROM connections WHERE provider='yoto' AND status != 'disconnected'"
            ).fetchone()
            is None
        )
