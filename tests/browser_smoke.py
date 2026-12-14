"""Exercise the installed wheel and real worker on disposable Compose volumes."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import socket
import subprocess
import tempfile
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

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

    def expect_published_video(video_id):
        expected = "yoto:#" + hashlib.sha256(video_id.encode("ascii")).hexdigest()
        compose(
            "exec",
            "-T",
            "web",
            "python",
            "-c",
            """import json
import sys
from pathlib import Path
card = json.loads(Path('/data/browser-fixture.json').read_text())
chapters = card['content']['chapters']
assert len(chapters) == 1
tracks = chapters[0]['tracks']
assert [track['trackUrl'] for track in tracks] == [sys.argv[1]]
""",
            expected,
        )

    try:
        compose("up", "-d", "--no-build", "--wait", "--wait-timeout", "70")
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
            expect(page).to_have_url(origin + "/")
            assert context.request.get(origin + "/setup").status == 404
            assert context.request.get(origin + "/recover").status == 404
            expect(page.locator("h1")).to_have_text("Home")
            expect(page.locator("[data-heartbeat]")).to_have_text("Online")
            if os.environ.get("SMOKE_SCREENSHOT"):
                page.screenshot(path=os.environ["SMOKE_SCREENSHOT"])
            page.get_by_text("Connect accounts").click()
            expect(page).to_have_url(origin + "/settings#connections")
            expect(page.locator("h1")).to_have_text("Settings")
            expect(
                page.get_by_role("navigation", name="Main").get_by_role("link")
            ).to_have_text(["Home", "Runs", "Settings"])
            expect(page.get_by_role("heading", level=2)).to_have_text(
                ["Connections", "Schedule", "Security"]
            )
            expect(page.get_by_role("button", name="Change password")).to_be_visible()
            expect(page.get_by_text("Confirm your identity")).to_have_count(0)
            expect(page.get_by_text("Import legacy data")).to_have_count(0)
            for provider in ("spotify", "yoto"):
                expect(
                    page.get_by_text(
                        origin + "/oauth/" + provider + "/callback", exact=True
                    )
                ).to_be_visible()
            # Intercept the real authorization redirects without contacting providers.
            for index, (provider, host) in enumerate(
                (("Spotify", "accounts.spotify.com"), ("Yoto", "login.yotoplay.com"))
            ):
                authorization_url = re.compile(
                    rf"^https://{re.escape(host)}/authorize\?"
                )
                page.route(
                    authorization_url, lambda route: route.fulfill(body="Sign in")
                )
                client_id = page.get_by_label("Client ID", exact=True).nth(index)
                client_id.fill("fixture")
                page.get_by_role("button", name=f"Save & connect {provider}").click()
                expect(page).to_have_url(authorization_url)
                query = parse_qs(urlsplit(page.url).query)
                assert query["client_id"] == ["fixture"]
                page.goto(
                    origin
                    + f"/oauth/{provider.lower()}/callback?"
                    + urlencode({"state": query["state"][0], "error": "access_denied"})
                )
                expect(
                    page.get_by_text("Authorization was not completed.")
                ).to_be_visible()
                expect(
                    page.get_by_role("button", name=f"Connect {provider}", exact=True)
                ).to_have_count(0)
                expect(client_id).to_have_value("fixture")
            assert page.get_by_label("Account label").count() == 0
            assert page.locator('form[data-oauth] input[name="label"]').count() == 0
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
            for path in ("/settings", "/runs", "/"):
                response = page.goto(origin + path)
                assert response.ok, path
                assert page.evaluate("document.body.scrollWidth <= innerWidth"), path
            page.get_by_role("button", name="Preview").click()
            expect(page.get_by_text("Failed", exact=True)).to_be_visible(timeout=20000)
            expect(
                page.get_by_text(
                    "Spotify · Authorize connection · Authorization required.",
                    exact=True,
                )
            ).to_be_visible()
            log = page.get_by_role("table", name="Run log")
            expect(log.get_by_role("columnheader")).to_have_text(
                ["Date", "Log level", "Log message"]
            )
            expect(log.locator("tbody tr").first).to_be_visible()
            assert page.evaluate("document.body.scrollWidth <= innerWidth")
            date_header = log.get_by_role("columnheader", name="Date")
            expect(date_header).to_have_attribute("aria-sort", "ascending")
            row_ids = log.locator("tbody tr").evaluate_all(
                "rows => rows.map(row => row.dataset.id)"
            )
            assert len(row_ids) > 1
            date_header.get_by_role("link", name="Date").click()
            expect(date_header).to_have_attribute("aria-sort", "descending")
            assert (
                log.locator("tbody tr").evaluate_all(
                    "rows => rows.map(row => row.dataset.id)"
                )
                == row_ids[::-1]
            )
            date_header.get_by_role("link", name="Date").press("Enter")
            expect(date_header).to_have_attribute("aria-sort", "ascending")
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
            expect(page.get_by_text("Previewed", exact=True)).to_be_visible(
                timeout=25000
            )
            expect(page.get_by_text("Fixture card", exact=True)).to_be_visible()
            expect(log.locator("tbody tr").first).to_be_visible()
            expect(log.get_by_text("1 MYO card found", exact=False)).to_be_visible()
            plan = log.get_by_role("row").filter(has_text="Card changes planned")
            plan.get_by_text("View track diff").click()
            expect(
                plan.locator(".diff-added").get_by_text("Fixture song - Artist")
            ).to_be_visible()
            assert page.evaluate("document.body.scrollWidth <= innerWidth")
            expect(page.get_by_label("Replace the content on this card")).to_have_count(
                0
            )
            page.goto(origin)
            page.get_by_role("button", name="Sync now").click()
            expect(page.get_by_text("Updated", exact=True)).to_be_visible(timeout=25000)
            expect_published_video("firstVideo1")
            synced_url = page.url
            expect(
                log.get_by_text("1 track in the proposed card", exact=False)
            ).to_be_visible()
            page.get_by_role("link", name="Fixture card").click()
            expect(
                page.get_by_role("table", name="Side-by-side track diff")
            ).to_be_visible()
            expect(page.get_by_text("Fixture song", exact=True).first).to_be_visible()
            page.goto(origin)
            expect(page.get_by_text("1 playlist", exact=False)).to_be_visible()
            page.get_by_role("button", name="Sync now").click()
            expect(page.get_by_text("Unchanged", exact=True)).to_be_visible(
                timeout=25000
            )
            page.route(
                "https://www.youtube-nocookie.com/embed/**",
                lambda route: route.fulfill(body="YouTube player fixture"),
            )
            page.goto(synced_url)
            plan = log.get_by_role("row").filter(has_text="Card changes planned")
            plan.get_by_text("View track diff").click()
            first_embed = "https://www.youtube-nocookie.com/embed/firstVideo1"
            with page.expect_request(first_embed) as preview_request:
                plan.get_by_role("button", name="Edit Fixture song - Artist").click()
            assert preview_request.value.header_value("referer") == origin + "/"
            editor = page.get_by_role("dialog", name="Fixture song - Artist")
            player = editor.locator("iframe")
            expect(player).to_have_attribute("src", first_embed)
            expect(editor.get_by_label("YouTube link")).to_have_value(
                "https://www.youtube.com/watch?v=firstVideo1"
            )
            editor.get_by_role("button", name="Close").click()
            comparison = page.get_by_role("table", name="Side-by-side track diff").first
            succeeded_track = comparison.get_by_role("cell").filter(
                has=page.locator(".diff-outcome.success")
            )
            succeeded_track.get_by_role(
                "button", name="Edit Fixture song - Artist"
            ).click()
            expect(
                editor.frame_locator("iframe").get_by_text("YouTube player fixture")
            ).to_be_visible()
            save = editor.get_by_role("button", name="Save", exact=True)
            expect(save).to_be_disabled()
            editor.get_by_label("YouTube link").fill("https://example.test/secondVid02")
            expect(player).to_be_hidden()
            expect(save).to_be_disabled()
            editor.get_by_label("YouTube link").fill("https://youtu.be/secondVid02?t=1")
            second_embed = "https://www.youtube-nocookie.com/embed/secondVid02"
            expect(player).to_have_attribute("src", second_embed)
            expect(
                comparison.get_by_role("link", name="YouTube", exact=True)
            ).to_have_attribute("href", "https://www.youtube.com/watch?v=firstVideo1")
            save.click()
            expect(
                comparison.get_by_role("link", name="YouTube", exact=True)
            ).to_have_attribute("href", "https://www.youtube.com/watch?v=secondVid02")
            saved_message = "YouTube link saved. The next sync will try this video without comparing lengths."
            expect(
                comparison.get_by_role("row")
                .filter(has_text="Fixture song - Artist")
                .get_by_role("status")
            ).to_have_text(saved_message)
            expect(page.get_by_text(saved_message, exact=True)).to_have_count(1)
            expect_published_video("firstVideo1")
            page.reload()
            expect(page.get_by_text(saved_message, exact=True)).to_have_count(0)
            expect(comparison.get_by_text("Replacement pending")).to_be_visible()
            page.get_by_role("link", name="Fixture card", exact=True).click()
            card_page = urlsplit(page.url).path.split("/")
            with page.expect_request(second_embed) as preview_request:
                comparison.get_by_role(
                    "button", name="Edit Fixture song - Artist"
                ).last.click()
            assert preview_request.value.header_value("referer") == origin + "/"
            expect(editor.get_by_label("YouTube link")).to_have_value(
                "https://www.youtube.com/watch?v=secondVid02"
            )
            editor.get_by_role("button", name="Close").click()
            assert page.evaluate("document.body.scrollWidth <= innerWidth")
            card_diff = page.locator("section").filter(
                has=page.get_by_role("heading", name="Last comparison")
            )
            expect(card_diff.get_by_text("Replacement pending")).to_be_visible()
            with page.expect_request(
                lambda request: (
                    request.url == origin + "/runs" and request.method == "POST"
                )
            ) as sync_request:
                card_diff.get_by_role("button", name="Sync", exact=True).click()
            sync_fields = parse_qs(sync_request.value.post_data)
            assert sync_fields["mode"] == ["sync"]
            assert sync_fields["account_id"] == [card_page[2]]
            assert sync_fields["card_id"] == [card_page[3]]
            expect(page.get_by_text("Updated", exact=True)).to_be_visible(timeout=25000)
            expect_published_video("secondVid02")
            expect(comparison.get_by_text("Replacement pending")).to_have_count(0)
            comparison.get_by_role(
                "button", name="Edit Fixture song - Artist"
            ).last.click()
            editor.get_by_label("YouTube link").fill("https://youtu.be/badLength01")
            save.click()
            expect(comparison.get_by_text(saved_message, exact=True)).to_be_visible()
            page.get_by_role("button", name="Sync", exact=True).first.click()
            expect(page.get_by_text("Updated", exact=True)).to_be_visible(timeout=25000)
            expect_published_video("badLength01")
            expect(
                comparison.get_by_text("Different duration", exact=False)
            ).to_have_count(0)
            expect(comparison.get_by_text("Replacement pending")).to_have_count(0)
            assert page.evaluate("document.body.scrollWidth <= innerWidth")
            page.get_by_role("link", name="Settings", exact=True).click()
            page.get_by_role("link", name="Schedule", exact=True).click()
            page.get_by_label("Interval in hours").fill("7")
            page.get_by_label("Enable automatic sync").check()
            page.get_by_role("button", name="Save schedule").click()
            expect(page.get_by_label("Enable automatic sync")).to_be_checked()
            compose(
                "up",
                "-d",
                "--no-build",
                "--force-recreate",
                "--wait",
                "--wait-timeout",
                "70",
            )
            page.goto(origin + "/settings#schedule")
            expect(page.get_by_label("Interval in hours")).to_have_value("7")
            page.get_by_role("button", name="Sign out").click()
            expect(page.locator("h1")).to_have_text("Sign in")
            assert page.get_by_role("link", name="Recover access").count() == 0
            page.get_by_label("Password", exact=True).fill(password)
            page.get_by_role("button", name="Sign in").click()
            expect(page.locator("h1")).to_have_text("Home")
            page.get_by_role("link", name="Settings", exact=True).click()
            page.get_by_role("link", name="Security", exact=True).click()
            updated_password = secrets.token_urlsafe(24)
            page.get_by_label("Current password").fill(password)
            page.get_by_label("New password").fill(updated_password)
            page.get_by_label("Repeat password").fill(updated_password)
            page.get_by_role("button", name="Change password").click()
            expect(page).to_have_url(origin + "/login")
            page.get_by_label("Password", exact=True).fill(updated_password)
            page.get_by_role("button", name="Sign in").click()
            expect(page.locator("h1")).to_have_text("Home")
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
