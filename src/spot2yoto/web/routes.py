"""Dashboard routes. Provider and job operations are delegated to services."""

from __future__ import annotations

import json
import time
import uuid

from flask import (
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_login import login_required
from werkzeug.security import check_password_hash, generate_password_hash

from spot2yoto.contracts import RunRequest
from spot2yoto.locks import FileLock, LockBusy

from . import _digest, _new_recovery, _password


def register_routes(app, db, settings, limiter, global_auth_limit):
    @app.get("/")
    @login_required
    def overview():
        c = db().conn
        success = c.execute(
            "SELECT value FROM metadata WHERE key=?", ("last_successful_sync",)
        ).fetchone()
        cards = [
            dict(r)
            for r in c.execute(
                "SELECT d.* FROM discovered_cards d JOIN connections c ON d.connection_id=c.id WHERE c.status!='disconnected' ORDER BY title"
            )
        ]
        linked_cards = [card for card in cards if json.loads(card["playlist_ids"])]
        unlinked_cards = [
            card for card in cards if not json.loads(card["playlist_ids"])
        ]
        return render_template(
            "overview.html",
            last_success=int(success[0]) if success else None,
            schedule=db().read_schedule(),
            connections=[
                dict(r)
                for r in c.execute(
                    "SELECT * FROM connections WHERE status != 'disconnected'"
                )
            ],
            runs=[
                dict(r)
                for r in c.execute(
                    "SELECT * FROM runs ORDER BY requested_at DESC LIMIT 10"
                )
            ],
            cards=linked_cards,
            unlinked_cards=unlinked_cards,
            worker=dict(c.execute("SELECT * FROM worker_status WHERE id=1").fetchone()),
        )

    @app.route("/settings/security", methods=["GET", "POST"])
    @limiter.limit("10 per minute; 30 per hour")
    @global_auth_limit
    @login_required
    def security_settings():
        if request.method == "POST":
            c = db().conn
            row = c.execute("SELECT password_hash FROM admin WHERE id=1").fetchone()
            if not check_password_hash(
                row[0], request.form.get("current_password", "")
            ):
                flash("Authentication failed.", "error")
            else:
                session["recent_auth"] = int(time.time())
                action = request.form.get("action", "reauthenticate")
                if action == "password":
                    try:
                        password = _password()
                        with db().transaction():
                            c.execute(
                                "UPDATE admin SET password_hash=?, session_generation=session_generation+1 WHERE id=1",
                                (generate_password_hash(password, method="scrypt"),),
                            )
                            c.execute("DELETE FROM oauth_attempts")
                        session.clear()
                        flash("Password updated. Sign in again.")
                        return redirect(url_for("login"), code=303)
                    except ValueError as exc:
                        flash(str(exc), "error")
                elif action == "recovery":
                    recovery = _new_recovery()
                    c.execute(
                        "UPDATE admin SET recovery_digest=? WHERE id=1",
                        (_digest(recovery),),
                    )
                    c.commit()
                    return render_template("recovery_code.html", recovery_code=recovery)
                elif action == "reauthenticate":
                    flash("Authentication confirmed.")
                else:
                    abort(400)
                return redirect(url_for("security_settings"), code=303)
        return render_template("security.html")

    @app.get("/connections")
    @login_required
    def connections():
        c = db().conn
        return render_template(
            "connections.html",
            connections=[
                dict(r)
                for r in c.execute(
                    "SELECT * FROM connections WHERE status != 'disconnected' ORDER BY provider,label"
                )
            ],
            provider_settings={
                r["provider"]: dict(r)
                for r in c.execute("SELECT * FROM provider_settings")
            },
            callbacks={
                p: settings.public_base_url.rstrip("/") + "/oauth/" + p + "/callback"
                for p in ("spotify", "yoto")
            },
        )

    @app.post("/connections/settings")
    @login_required
    def connection_settings():
        provider, client_id = (
            request.form.get("provider"),
            request.form.get("client_id", "").strip(),
        )
        if (
            provider not in ("spotify", "yoto")
            or not client_id
            or len(client_id) > 256
            or not client_id.isascii()
            or not all(ch.isalnum() or ch in "_-" for ch in client_id)
        ):
            abort(400)
        c = db().conn
        row = c.execute(
            "SELECT client_id FROM provider_settings WHERE provider=?", (provider,)
        ).fetchone()
        if row and row[0] != client_id:
            if request.form.get("confirm") != "yes":
                abort(409)
            if time.time() - session.get("recent_auth", 0) > 300:
                flash("Confirm your password before changing a client ID.", "error")
                return redirect(url_for("security_settings"), code=303)
        try:
            with (
                FileLock(settings.data_dir / "sync.lock", blocking=False),
                db().transaction(),
            ):
                if (
                    c.execute(
                        "SELECT client_id FROM provider_settings WHERE provider=?",
                        (provider,),
                    ).fetchone()
                    != row
                ):
                    abort(409)
                c.execute(
                    "INSERT INTO provider_settings(provider,client_id) VALUES(?,?) ON CONFLICT(provider) DO UPDATE SET client_id=excluded.client_id,revision=revision+1",
                    (provider, client_id),
                )
                c.execute("DELETE FROM oauth_attempts WHERE provider=?", (provider,))
                if row and row[0] != client_id:
                    c.execute(
                        "UPDATE connections SET status='reconnect_required', generation=generation+1 WHERE provider=? AND status != 'disconnected'",
                        (provider,),
                    )
        except LockBusy:
            abort(409)
        flash("Connection settings saved.")
        return redirect(url_for("connections"), code=303)

    @app.route("/schedule", methods=["GET", "POST"])
    @login_required
    def schedule():
        if request.method == "POST":
            try:
                changed = db().update_schedule(
                    request.form.get("enabled") == "on",
                    int(request.form.get("interval_hours", "")),
                    int(request.form.get("revision", "")),
                    int(time.time()),
                )
            except ValueError:
                abort(400)
            if not changed:
                abort(409)
            return redirect(url_for("schedule"), code=303)
        return render_template("schedule.html", schedule=db().read_schedule())

    @app.post("/runs")
    @login_required
    def create_run():
        mode = request.form.get("mode")
        if mode not in ("sync", "preview"):
            abort(400)
        account = request.form.get("account_id") or None
        card = request.form.get("card_id") or None
        if card and not account:
            abort(400)
        if (
            account
            and not db()
            .conn.execute(
                "SELECT 1 FROM connections WHERE id=? AND provider='yoto' AND status='connected'",
                (account,),
            )
            .fetchone()
        ):
            abort(404)
        if (
            card
            and not db()
            .conn.execute(
                "SELECT 1 FROM discovered_cards WHERE connection_id=? AND card_id=?",
                (account, card),
            )
            .fetchone()
        ):
            abort(404)
        target = {
            k: v for k, v in (("account_id", account), ("card_id", card)) if v
        } or None
        run_id, _, busy = db().enqueue_or_get(
            RunRequest(str(uuid.uuid4()), "manual", mode, target, int(time.time()))
        )
        if busy:
            return render_template(
                "error.html",
                message="Another run is active.",
                status=409,
                run_id=run_id,
            ), 409
        return redirect(url_for("run_detail", run_id=run_id), code=303)

    @app.get("/runs")
    @login_required
    def runs():
        cursor = request.args.get("cursor")
        if cursor:
            try:
                timestamp, run_id = cursor.split(":", 1)
                timestamp = int(timestamp)
                uuid.UUID(run_id)
            except (ValueError, TypeError):
                abort(400)
            rows = [
                dict(r)
                for r in db().conn.execute(
                    "SELECT * FROM runs WHERE requested_at < ? OR (requested_at = ? AND id < ?) ORDER BY requested_at DESC,id DESC LIMIT 101",
                    (timestamp, timestamp, run_id),
                )
            ]
        else:
            rows = [
                dict(r)
                for r in db().conn.execute(
                    "SELECT * FROM runs ORDER BY requested_at DESC,id DESC LIMIT 101"
                )
            ]
        next_cursor = (
            f"{rows[99]['requested_at']}:{rows[99]['id']}" if len(rows) > 100 else None
        )
        return render_template("runs.html", runs=rows[:100], next_cursor=next_cursor)

    @app.get("/runs/<run_id>")
    @login_required
    def run_detail(run_id):
        c = db().conn
        row = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            abort(404)
        try:
            after = max(0, int(request.args.get("after", 0)))
        except ValueError:
            abort(400)
        return render_template(
            "run.html",
            run=dict(row),
            accounts=[
                dict(r)
                for r in c.execute(
                    "SELECT * FROM run_accounts WHERE run_id=?", (run_id,)
                )
            ],
            cards=[
                dict(r)
                for r in c.execute("SELECT * FROM run_cards WHERE run_id=?", (run_id,))
            ],
            events=[
                dict(r)
                for r in c.execute(
                    "SELECT * FROM run_events WHERE run_id=? AND sequence>? ORDER BY sequence LIMIT 100",
                    (run_id, after),
                )
            ],
        )

    @app.get("/runs/<run_id>/events")
    @login_required
    def events(run_id):
        try:
            after = max(0, int(request.args.get("after", 0)))
        except ValueError:
            abort(400)
        c = db().conn
        run = c.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            abort(404)
        return jsonify(
            status=run[0],
            events=[
                dict(r)
                for r in c.execute(
                    "SELECT * FROM run_events WHERE run_id=? AND sequence>? ORDER BY sequence LIMIT 100",
                    (run_id, after),
                )
            ],
        )

    @app.get("/status")
    @login_required
    def status():
        row = db().conn.execute("SELECT * FROM worker_status WHERE id=1").fetchone()
        return jsonify(worker=dict(row), schedule=db().read_schedule())

    @app.get("/cards/<connection>/<card>")
    @login_required
    def card_detail(connection, card):
        c = db().conn
        row = c.execute(
            "SELECT * FROM discovered_cards WHERE connection_id=? AND card_id=?",
            (connection, card),
        ).fetchone()
        if not row:
            abort(404)
        item = dict(row)
        item["playlist_ids"] = json.loads(item["playlist_ids"])
        confirmed = db().get_confirmed_card(connection, card)
        if confirmed:
            confirmed["tracks"] = db().get_confirmed_tracks(connection, card)
        latest_row = c.execute(
            "SELECT rc.data FROM run_cards rc JOIN runs r ON r.id=rc.run_id WHERE rc.connection_id=? AND rc.card_id=? ORDER BY r.requested_at DESC,r.id DESC LIMIT 1",
            (connection, card),
        ).fetchone()
        latest = json.loads(latest_row[0]) if latest_row else None
        return render_template(
            "card.html",
            card=item,
            confirmed=confirmed,
            latest=latest,
            unresolved=db().unresolved(connection, card),
            backups=db().get_recovery_versions(connection, card),
        )

    @app.post("/reviews/<review_id>/apply")
    @login_required
    def apply_review(review_id):
        if request.form.get("confirm") != "yes":
            abort(400)
        if time.time() - session.get("recent_auth", 0) > 300:
            flash("Confirm your password before applying a review.", "error")
            return redirect(url_for("security_settings"), code=303)
        review = db().get_review(review_id)
        if not review:
            abort(404)
        scope = review["scope"]
        context = db().review_context(scope.get("account_id"))
        if (
            not context
            or any(scope.get(k) != v for k, v in context.items())
            or scope.get("admin_generation") != int(session.get("_user_id", 0))
        ):
            abort(409)
        target = {"account_id": scope["account_id"], "card_id": scope["card_id"]}
        mode = "restore" if scope.get("operation") == "restore" else "sync"
        if mode == "restore":
            target["backup_id"] = scope["backup_id"]
        try:
            run_id, _, busy = db().enqueue_reviewed(
                RunRequest(
                    str(uuid.uuid4()),
                    "manual",
                    mode,
                    target,
                    int(time.time()),
                    review_id,
                ),
                int(time.time()),
            )
        except ValueError:
            abort(409)
        if busy:
            return render_template(
                "error.html",
                message="Another run is active.",
                status=409,
                run_id=run_id,
            ), 409
        return redirect(url_for("run_detail", run_id=run_id), code=303)

    @app.post("/backups/<backup_id>/restore")
    @login_required
    def preview_restore(backup_id):
        if request.form.get("confirm") != "yes":
            abort(400)
        backup = db().get_write(backup_id)
        if not backup or backup["status"] != "confirmed":
            abort(404)
        target = {
            "account_id": backup["connection_id"],
            "card_id": backup["card_id"],
            "backup_id": backup_id,
        }
        run_id, _, busy = db().enqueue_or_get(
            RunRequest(str(uuid.uuid4()), "manual", "preview", target, int(time.time()))
        )
        if busy:
            return render_template(
                "error.html",
                message="Another run is active.",
                status=409,
                run_id=run_id,
            ), 409
        return redirect(url_for("run_detail", run_id=run_id), code=303)

    @app.route("/settings/import", methods=["GET", "POST"])
    @login_required
    def legacy_import():
        from spot2yoto.legacy import import_legacy, inspect_legacy

        try:
            if request.method == "POST":
                if request.form.get("confirm") != "yes":
                    abort(400)
                import_legacy(settings, db())
                flash("Legacy import completed.")
                return redirect(url_for("legacy_import"), code=303)
            result = inspect_legacy(settings, db())
        except ValueError as exc:
            result = {"error": str(exc)}
        return render_template("import.html", inspection=result)

    from .oauth_routes import register_oauth

    register_oauth(app, db, settings)
