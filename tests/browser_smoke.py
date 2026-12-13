"""Exercise the installed wheel and real worker on disposable Compose volumes."""

from __future__ import annotations

import os
import secrets
import socket
import subprocess
import tempfile
import uuid
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


def exercise(project: Path):
    # Compose uses a fresh namespace and a disposable copy of the release template.
    name = "spot2yoto-smoke-" + uuid.uuid4().hex[:12]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    template = Path("docker-compose.yml").read_text()
    image = os.environ.get("SMOKE_IMAGE", "spot2yoto:local")
    template = template.replace("spot2yoto:local", image)
    fixture = Path(__file__).with_name("browser_fake_worker.py").resolve()
    template = template.replace(
        """    command: ["python", "-m", "spot2yoto.worker"]
    volumes:
      - data:/data""",
        """    command: ["python", "/test-fixtures/browser_fake_worker.py"]
    volumes:
      - FIXTURE_PATH:/test-fixtures/browser_fake_worker.py:ro
      - data:/data""",
    ).replace("FIXTURE_PATH", str(fixture))
    assert template.count("127.0.0.1:8080") == 3
    (project / "docker-compose.yml").write_text(
        template.replace("127.0.0.1:8080", f"127.0.0.1:{port}", 2)
    )
    password = secrets.token_urlsafe(24)

    def compose(*args):
        return subprocess.run(
            [
                "docker",
                "compose",
                "-p",
                name,
                "-f",
                str(project / "docker-compose.yml"),
                *args,
            ],
            check=True,
            cwd=project,
            timeout=120,
        )

    try:
        compose("up", "-d", "--wait", "--wait-timeout", "70")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                channel=os.environ.get("CHROME_CHANNEL"),
                args=["--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"],
            )
            context = browser.new_context(
                viewport={"width": 1280, "height": 800}, service_workers="block"
            )
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.set_default_timeout(12000)
            page.goto(origin)
            expect(page).to_have_url(origin + "/setup")
            expect(page.locator('input[name="claim_code"]')).to_have_count(0)
            page.get_by_label("New password").fill(password)
            page.get_by_label("Repeat password").fill(password)
            page.get_by_role("button", name="Create administrator").click()
            expect(page.locator("code.secret")).to_have_count(1)
            recovery_code = page.locator("code.secret").inner_text()
            assert context.request.get(origin + "/setup").status == 404
            page.get_by_text("Continue").click()
            expect(page.locator("h1")).to_have_text("Overview")
            expect(page.locator("[data-heartbeat]")).to_have_text("Online")
            if os.environ.get("SMOKE_SCREENSHOT"):
                page.screenshot(path=os.environ["SMOKE_SCREENSHOT"])
            page.get_by_text("Connect accounts").click()
            for provider in ("Spotify", "Yoto"):
                page.get_by_label("Client ID").nth(int(provider == "Yoto")).fill(
                    "fixture"
                )
                page.get_by_role("button", name=f"Save {provider} ID").click()
                expect(page.get_by_text("Connection settings saved.")).to_be_visible()
            # Intercept the real authorization redirect without contacting a provider.
            from urllib.parse import parse_qs, urlencode, urlsplit

            csrf = page.locator(
                'form[action="/connections/yoto/start"] input[name="csrf_token"]'
            ).input_value()
            response = context.request.post(
                origin + "/connections/yoto/start",
                form={"label": "Denied fixture", "csrf_token": csrf},
                headers={"Origin": origin},
                max_redirects=0,
            )
            assert response.status == 303
            state = parse_qs(urlsplit(response.headers["location"]).query)["state"][0]
            page.goto(
                origin
                + "/oauth/yoto/callback?"
                + urlencode({"state": state, "error": "access_denied"})
            )
            expect(page.get_by_text("Authorization was not completed.")).to_be_visible()
            # Supply only fixture identifiers. Missing credentials must stop provider I/O.
            compose(
                "exec",
                "-T",
                "web",
                "python",
                "-c",
                "import sqlite3,uuid; db=sqlite3.connect('/data/state.db'); "
                "db.executemany(\"INSERT INTO connections(id,provider,label,status) VALUES(?,?,?,'connected')\", "
                "[(str(uuid.uuid4()),p,p) for p in ('spotify','yoto')]); db.commit()",
            )
            page.set_viewport_size({"width": 360, "height": 800})
            for path in (
                "/connections",
                "/schedule",
                "/runs",
                "/settings/security",
                "/settings/import",
                "/",
            ):
                response = page.goto(origin + path)
                assert response.ok, path
                assert page.evaluate("document.body.scrollWidth <= innerWidth"), path
            page.get_by_role("button", name="Preview").click()
            expect(page.get_by_text("Failed", exact=True)).to_be_visible(timeout=20000)
            expect(page.get_by_text("Auth required.", exact=False)).to_be_visible()
            expect(page.locator("#events li").first).to_be_visible()
            # Install short-lived fixture credentials only after checking missing auth.
            compose(
                "exec",
                "-T",
                "web",
                "python",
                "-c",
                "import time; from pathlib import Path; from spot2yoto.state import StateDB; from spot2yoto.tokens import TokenStore; db=StateDB(Path('/data/state.db')); store=TokenStore(Path('/credentials')); rows=db.conn.execute('SELECT id,provider FROM connections').fetchall(); [store.save(r['id'], {'provider':r['provider'],'generation':1,'access_token':'fixture','refresh_token':'fixture','expires_at':time.time()+3600}) for r in rows]; db.close()",
            )
            page.goto(origin)
            page.get_by_role("button", name="Preview").click()
            expect(
                page.get_by_role("button", name="Apply reviewed changes")
            ).to_be_visible(timeout=25000)
            expect(page.get_by_text("Fixture card", exact=True)).to_be_visible()
            expect(page.locator("#events li").first).to_be_visible()
            page.get_by_label("Replace the content on this card").check()
            page.get_by_role("button", name="Apply reviewed changes").click()
            expect(page.get_by_text("Updated", exact=True)).to_be_visible(timeout=25000)
            page.get_by_role("link", name="Fixture card").click()
            expect(page.get_by_text("Fixture song", exact=True).first).to_be_visible()
            page.goto(origin)
            expect(page.get_by_text("1 playlist", exact=False)).to_be_visible()
            page.get_by_role("button", name="Sync now").click()
            expect(page.get_by_text("Unchanged", exact=True)).to_be_visible(
                timeout=25000
            )
            page.get_by_role("link", name="Schedule", exact=True).click()
            page.get_by_label("Interval in hours").fill("7")
            page.get_by_label("Enable automatic sync").check()
            page.get_by_role("button", name="Save schedule").click()
            expect(page.get_by_label("Enable automatic sync")).to_be_checked()
            compose("up", "-d", "--force-recreate", "--wait", "--wait-timeout", "70")
            page.goto(origin + "/schedule")
            expect(page.get_by_label("Interval in hours")).to_have_value("7")
            page.get_by_role("button", name="Sign out").click()
            expect(page.locator("h1")).to_have_text("Sign in")
            page.get_by_label("Password", exact=True).fill(password)
            page.get_by_role("button", name="Sign in").click()
            expect(page.locator("h1")).to_have_text("Overview")
            page.get_by_role("button", name="Sign out").click()
            expect(page.locator("h1")).to_have_text("Sign in")
            page.get_by_role("link", name="Recover access").click()
            page.get_by_label("Recovery code").fill(recovery_code)
            new_password = secrets.token_urlsafe(24)
            page.get_by_label("New password").fill(new_password)
            page.get_by_label("Repeat password").fill(new_password)
            page.get_by_role("button", name="Reset password").click()
            expect(page.locator("code.secret")).to_have_count(1)
            page.get_by_text("Continue").click()
            page.get_by_label("Password", exact=True).fill(new_password)
            page.get_by_role("button", name="Sign in").click()
            expect(page.locator("h1")).to_have_text("Overview")
            assert not errors, errors
            context.close()
            browser.close()
    except Exception:
        compose("logs", "--tail", "25")
        raise
    finally:
        compose("down", "--volumes", "--timeout", "15")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        exercise(Path(directory))
