"""Dashboard routes. Provider and job operations are delegated to services."""

from __future__ import annotations

import json
import time
import uuid
from collections import defaultdict

from flask import (
    abort,
    flash,
    get_flashed_messages,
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
from spot2yoto.download import audio_recipe
from spot2yoto.youtube import VIDEO_ID, video_id_from_url, watch_url

from . import _password
from .presentation import (
    card_diff_id,
    comparison_track_ids,
    present_event,
    track_comparison,
)


def register_routes(app, db, settings, limiter, global_auth_limit):
    def youtube_comparisons(comparisons):
        track_ids = set()
        proposed = defaultdict(set)
        for card_key, comparison in comparisons:
            if comparison:
                track_ids.update(comparison_track_ids(comparison))
                proposed[card_key].update(comparison["after_track_ids"])
        matches = db().get_youtube_matches(track_ids) if track_ids else {}
        links = {
            track_id: match["youtube_override_id"] or match["youtube_video_id"]
            for track_id, match in matches.items()
        }
        overrides = {
            track_id: match["youtube_override_id"]
            for track_id, match in matches.items()
            if match["youtube_override_id"]
        }
        pending = {}
        for card_key, ids in proposed.items():
            candidates = ids & overrides.keys()
            if not candidates or not all(card_key):
                continue
            applied = {
                track["track_id"]: track
                for track in db().get_confirmed_tracks(*card_key)
            }
            pending[card_key] = {
                track_id
                for track_id in candidates
                if not override_applied(
                    card_key[0], applied.get(track_id), overrides[track_id]
                )
            }
        automatic_duration_approvals = {
            track_id: match["duration_approval_ms"]
            for track_id, match in matches.items()
            if not match["youtube_override_id"]
        }
        return links, pending, automatic_duration_approvals

    def override_applied(connection, track, override):
        if not track:
            return False
        if "youtube_override_id" in track:
            return track["youtube_override_id"] == override
        # Older confirmed rows identify their audio by checksum rather than video ID.
        staged = db().get_staged_audio(
            connection, track["track_id"], audio_recipe(override)
        )
        return bool(
            staged
            and track.get("file_sha256")
            and track["file_sha256"] == staged.get("file_sha256")
            and track.get("transcoded_sha256") == staged.get("transcoded_sha256")
        )

    def syncable_cards():
        return {
            tuple(row)
            for row in db().conn.execute(
                """SELECT d.connection_id,d.card_id FROM discovered_cards d
                   JOIN connections c ON c.id=d.connection_id
                   WHERE c.provider='yoto' AND c.status='connected'
                     AND json_array_length(d.playlist_ids)>0"""
            )
        }

    def run_sync_targets(run):
        if run["status"] in ("queued", "running") or (
            json.loads(run["target"]) or {}
        ).get("backup_id"):
            return set()
        return syncable_cards()

    def skipped_tracks(run_id):
        skips = defaultdict(list)
        for row in db().conn.execute(
            "SELECT fields FROM run_events WHERE run_id=? AND code='track_skipped' ORDER BY sequence",
            (run_id,),
        ):
            details = json.loads(row[0])
            skips[details.get("account_id"), details.get("card_id")].append(details)
        return skips

    def card_comparisons(connection, card, confirmed_tracks):
        row = (
            db()
            .conn.execute(
                """SELECT rc.run_id, json_extract(rc.data, '$.diff') AS diff,
                      CASE WHEN r.mode='sync' THEN rc.outcome END AS outcome
               FROM run_cards rc JOIN runs r ON r.id=rc.run_id
               WHERE rc.connection_id=? AND rc.card_id=?
                 AND json_type(rc.data, '$.diff.after_titles')='array'
               ORDER BY r.requested_at DESC,r.id DESC LIMIT 1""",
                (connection, card),
            )
            .fetchone()
        )
        latest = None
        if row:
            diff = json.loads(row["diff"])
            skips = (
                skipped_tracks(row["run_id"]).get((connection, card), ())
                if diff.get("failed_positions") and "track_failures" not in diff
                else ()
            )
            latest = track_comparison(diff, row["outcome"], skips)
            if latest:
                latest["run_id"] = row["run_id"]
        baseline = None
        # Older comparisons lack Spotify IDs. The confirmed track list still has them.
        if confirmed_tracks and not comparison_track_ids(latest):
            titles = [
                track.get("title") or track.get("name") or track["track_id"]
                for track in confirmed_tracks
            ]
            baseline = track_comparison(
                {
                    "before_titles": titles,
                    "after_titles": titles,
                    "after_track_ids": [
                        track["track_id"] for track in confirmed_tracks
                    ],
                }
            )
        return latest, baseline

    app.add_template_global(watch_url, "youtube_watch_url")

    @app.get("/")
    @login_required
    def home():
        c = db().conn
        active_run = c.execute(
            """SELECT id,mode,status,EXISTS(
                   SELECT 1 FROM metadata WHERE key='pending_connection_preview'
               ) AS connection_preview_waiting
               FROM runs WHERE status IN ('queued','running')"""
        ).fetchone()
        success = c.execute(
            "SELECT value FROM metadata WHERE key=?", ("last_successful_sync",)
        ).fetchone()
        cards = [
            dict(r)
            for r in c.execute(
                """SELECT d.* FROM discovered_cards d
                   JOIN connections c ON d.connection_id=c.id
                   WHERE c.status!='disconnected' ORDER BY d.title"""
            )
        ]
        for card in cards:
            card["playlist_ids"] = json.loads(card["playlist_ids"])
        return render_template(
            "home.html",
            active_run=active_run,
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
            cards=[card for card in cards if card["playlist_ids"]],
            unlinked_cards=[card for card in cards if not card["playlist_ids"]],
            worker=dict(c.execute("SELECT * FROM worker_status WHERE id=1").fetchone()),
        )

    @app.post("/settings/security")
    @limiter.limit("10 per minute; 30 per hour")
    @global_auth_limit
    @login_required
    def change_password():
        c = db().conn
        password_hash = c.execute(
            "SELECT password_hash FROM admin WHERE id=1"
        ).fetchone()[0]
        if not check_password_hash(
            password_hash, request.form.get("current_password", "")
        ):
            flash("Authentication failed.", "error")
            return redirect(url_for("settings_page"), code=303)
        try:
            password = _password()
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("settings_page"), code=303)
        new_hash = generate_password_hash(password, method="scrypt")
        with db().transaction():
            changed = c.execute(
                "UPDATE admin SET password_hash=?, session_generation=session_generation+1 WHERE id=1 AND password_hash=?",
                (new_hash, password_hash),
            )
            if not changed.rowcount:
                abort(409)
            c.execute("DELETE FROM oauth_attempts")
        session.clear()
        flash("Password updated. Sign in again.")
        return redirect(url_for("login"), code=303)

    @app.get("/connections", defaults={"section": "connections"})
    @app.get("/schedule", defaults={"section": "schedule"})
    @app.get("/settings/security", defaults={"section": "security"})
    @login_required
    def settings_redirect(section):
        return redirect(url_for("settings_page", _anchor=section))

    @app.get("/settings")
    @login_required
    def settings_page():
        c = db().conn
        return render_template(
            "settings.html",
            schedule=db().read_schedule(),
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

    @app.post("/schedule")
    @login_required
    def schedule():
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
        return redirect(url_for("settings_page", _anchor="schedule"), code=303)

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
        run = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if not run:
            abort(404)
        try:
            after = max(0, int(request.args.get("after", 0)))
        except ValueError:
            abort(400)
        descending = request.args.get("order") == "desc"
        direction, comparison = ("DESC", "<") if descending else ("ASC", ">")
        # Poll for events written after this page's snapshot, regardless of display order.
        event_cursor = c.execute(
            "SELECT COALESCE(MAX(sequence), 0) FROM run_events WHERE run_id=?",
            (run_id,),
        ).fetchone()[0]

        def page_events(after):
            return c.execute(
                f"""SELECT * FROM run_events WHERE run_id=? AND sequence<=?
                    AND (?=0 OR (timestamp, sequence) {comparison} (
                        SELECT timestamp, sequence FROM run_events WHERE run_id=? AND sequence=?
                    ))
                    ORDER BY timestamp {direction}, sequence {direction} LIMIT 101""",
                (run_id, event_cursor, after, run_id, after),
            ).fetchall()

        event_rows = page_events(after)
        focus = request.args.get("focus", type=int)
        if focus and all(row["sequence"] != focus for row in event_rows[:100]):
            # A saved diff can come from the live log outside the current page.
            before_focus, reverse = (">", "ASC") if descending else ("<", "DESC")
            previous = c.execute(
                f"""SELECT sequence FROM run_events WHERE run_id=? AND sequence<=?
                    AND (timestamp, sequence) {before_focus} (
                        SELECT timestamp, sequence FROM run_events WHERE run_id=? AND sequence=?
                    ) ORDER BY timestamp {reverse}, sequence {reverse} LIMIT 1""",
                (run_id, event_cursor, run_id, focus),
            ).fetchone()
            after = previous[0] if previous else 0
            event_rows = page_events(after)
        skips = skipped_tracks(run_id) if run["mode"] == "sync" else {}
        events = [present_event(row, skips) for row in event_rows[:100]]
        connection_failure = c.execute(
            "SELECT fields FROM run_events WHERE run_id=? AND code='connection_failed' ORDER BY sequence LIMIT 1",
            (run_id,),
        ).fetchone()
        cards = []
        for row in c.execute(
            """SELECT rc.*, c.scopes AS yoto_scopes
               FROM run_cards rc
               LEFT JOIN connections c ON c.id=rc.connection_id
                   AND c.provider='yoto' AND c.status='connected'
               WHERE rc.run_id=?""",
            (run_id,),
        ):
            item = dict(row)
            item["info"] = json.loads(item.pop("data"))
            item["comparison"] = track_comparison(
                item["info"].get("diff"),
                row["outcome"] if run["mode"] == "sync" else None,
                skips.get((row["connection_id"], row["card_id"]), ()),
            )
            cards.append(item)
        has_next_events = len(event_rows) > 100
        links, pending, automatic_duration_approvals = youtube_comparisons(
            [
                *(
                    ((item["connection_id"], item["card_id"]), item["comparison"])
                    for item in cards
                ),
                *((event["card_key"], event["track_comparison"]) for event in events),
            ]
        )
        return render_template(
            "run.html",
            run=dict(run),
            accounts=[
                dict(r)
                for r in c.execute(
                    "SELECT * FROM run_accounts WHERE run_id=?", (run_id,)
                )
            ],
            cards=cards,
            events=events,
            youtube_links=links,
            pending_audio=pending,
            automatic_duration_approvals=automatic_duration_approvals,
            youtube_notices=get_flashed_messages(category_filter=("youtube_edit",)),
            syncable=run_sync_targets(run),
            after=after,
            descending=descending,
            focus=focus,
            event_cursor=event_cursor,
            has_next_events=has_next_events,
            connection_failure=json.loads(connection_failure[0])
            if connection_failure
            else None,
        )

    @app.get("/runs/<run_id>/events")
    @login_required
    def events(run_id):
        try:
            after = max(0, int(request.args.get("after", 0)))
        except ValueError:
            abort(400)
        c = db().conn
        run = c.execute(
            "SELECT status,target FROM runs WHERE id=?", (run_id,)
        ).fetchone()
        if not run:
            abort(404)
        rows = c.execute(
            "SELECT * FROM run_events WHERE run_id=? AND sequence>? ORDER BY sequence LIMIT 100",
            (run_id, after),
        ).fetchall()
        skips = (
            skipped_tracks(run_id)
            if any(row["code"] == "card_finished" for row in rows)
            else {}
        )
        events = [present_event(row, skips) for row in rows]
        links, pending, automatic_duration_approvals = youtube_comparisons(
            (event["card_key"], event["track_comparison"]) for event in events
        )
        syncable = run_sync_targets(run)
        for event in events:
            card_key = event.pop("card_key")
            diff_id = event.pop("diff_id")
            if comparison := event.pop("track_comparison"):
                event["track_diff_html"] = render_template(
                    "log_comparison.html",
                    comparison=comparison,
                    youtube_links=links,
                    pending_audio=pending.get(card_key, ()),
                    automatic_duration_approvals=automatic_duration_approvals,
                    diff_id=diff_id,
                    sync_target=card_key if card_key in syncable else None,
                    duration_url=url_for(
                        "approve_duration",
                        run_id=run_id,
                        connection=card_key[0],
                        card=card_key[1],
                        event=event["sequence"],
                    )
                    if all(card_key) and comparison["duration_mismatches"]
                    else None,
                    save_url=url_for(
                        "save_event_youtube_link",
                        run_id=run_id,
                        sequence=event["sequence"],
                    ),
                )
        return jsonify(status=run[0], events=events)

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
        latest, baseline = card_comparisons(
            connection, card, confirmed["tracks"] if confirmed else []
        )
        card_key = (connection, card)
        links, pending, automatic_duration_approvals = youtube_comparisons(
            (card_key, item) for item in (latest, baseline)
        )
        return render_template(
            "card.html",
            card=item,
            confirmed=confirmed,
            latest=latest,
            baseline=baseline,
            youtube_links=links,
            pending_audio=pending.get(card_key, ()),
            automatic_duration_approvals=automatic_duration_approvals,
            youtube_notices=get_flashed_messages(category_filter=("youtube_edit",)),
            sync_target=card_key if card_key in syncable_cards() else None,
            unresolved=db().unresolved(connection, card),
            backups=db().get_recovery_versions(connection, card),
        )

    def save_comparison_youtube_link(comparisons, destination):
        track_id = request.form.get("track_id")
        cells = [
            f"{diff_id}-{side}-{position}"
            for diff_id, comparison in comparisons.items()
            if comparison and track_id
            for side in ("after", "before")
            for position, candidate in enumerate(comparison[f"{side}_track_ids"], 1)
            if candidate == track_id
        ]
        if not cells:
            abort(404)
        video_id = video_id_from_url(request.form.get("youtube_url", ""))
        if video_id is None:
            flash("Enter a valid HTTPS link to a YouTube video.", "error")
        elif not db().update_youtube_link(track_id, video_id):
            abort(404)
        else:
            cell = request.form.get("diff_cell")
            flash(cell if cell in cells else cells[0], "youtube_edit")
            if cell in cells:
                destination += f"#{cell}"
        return redirect(destination, code=303)

    def run_return_url(run_id, focus=None):
        return url_for(
            "run_detail",
            run_id=run_id,
            order="desc" if request.args.get("order") == "desc" else None,
            after=request.args.get("after", type=int) or None,
            focus=focus if request.form.get("diff_cell") else None,
        )

    @app.post("/cards/<connection>/<card>/youtube")
    @login_required
    def save_youtube_link(connection, card):
        state = db()
        preview_id = request.args.get("preview")
        if run_id := preview_id or request.args.get("run"):
            row = state.conn.execute(
                """SELECT rc.data, r.mode FROM run_cards rc JOIN runs r ON r.id=rc.run_id
                   WHERE r.id=? AND rc.connection_id=? AND rc.card_id=?""",
                (run_id, connection, card),
            ).fetchone()
            if not row or (preview_id and row["mode"] != "preview"):
                abort(404)
            comparisons = {
                card_diff_id(connection, card, run_id): track_comparison(
                    json.loads(row["data"]).get("diff")
                )
            }
            destination = run_return_url(run_id)
        else:
            latest, baseline = card_comparisons(
                connection, card, state.get_confirmed_tracks(connection, card)
            )
            diff_id = card_diff_id(connection, card)
            comparisons = {
                f"{diff_id}-latest": latest,
                f"{diff_id}-confirmed": baseline,
            }
            destination = url_for("card_detail", connection=connection, card=card)
        return save_comparison_youtube_link(comparisons, destination)

    @app.post("/runs/<run_id>/events/<int:sequence>/youtube")
    @login_required
    def save_event_youtube_link(run_id, sequence):
        row = (
            db()
            .conn.execute(
                "SELECT fields FROM run_events WHERE run_id=? AND sequence=?",
                (run_id, sequence),
            )
            .fetchone()
        )
        if not row:
            abort(404)
        comparison = track_comparison(json.loads(row["fields"]).get("plan"))
        return save_comparison_youtube_link(
            {f"diff-{run_id}-event-{sequence}": comparison},
            run_return_url(run_id, sequence),
        )

    @app.post("/runs/<run_id>/cards/<connection>/<card>/duration")
    @login_required
    def approve_duration(run_id, connection, card):
        row = (
            db()
            .conn.execute(
                """SELECT rc.data,rc.outcome FROM run_cards rc JOIN runs r ON r.id=rc.run_id
               WHERE rc.run_id=? AND rc.connection_id=? AND rc.card_id=? AND r.mode='sync'""",
                (run_id, connection, card),
            )
            .fetchone()
        )
        if not row:
            abort(404)
        diff = json.loads(row["data"]).get("diff")
        skips = (
            skipped_tracks(run_id).get((connection, card), ())
            if diff and "track_failures" not in diff
            else ()
        )
        comparison = track_comparison(diff, row["outcome"], skips)
        position = request.form.get("position", type=int)
        mismatch = (
            comparison["duration_mismatches"].get(position) if comparison else None
        )
        if not mismatch or position > len(comparison["after_track_ids"]):
            abort(404)
        track_id = comparison["after_track_ids"][position - 1]
        video_id = request.form.get("video_id", "")
        if not track_id or not VIDEO_ID.fullmatch(video_id):
            abort(400)
        if mismatch["video_id"] not in (
            None,
            video_id,
        ) or not db().approve_track_duration(
            track_id, video_id, mismatch["duration_ms"]
        ):
            abort(409)

        if request.args.get("back") == "card":
            return redirect(
                url_for(
                    "card_detail",
                    connection=connection,
                    card=card,
                    _anchor=f"{card_diff_id(connection, card)}-latest-after-{position}",
                ),
                code=303,
            )
        event = request.args.get("event", type=int)
        diff_id = (
            f"diff-{run_id}-event-{event}"
            if event
            else card_diff_id(connection, card, run_id)
        )
        return redirect(
            f"{run_return_url(run_id, event)}#{diff_id}-after-{position}", code=303
        )

    @app.post("/reviews/<review_id>/apply")
    @login_required
    def apply_review(review_id):
        if request.form.get("confirm") != "yes":
            abort(400)
        if time.time() - session.get("recent_auth", 0) > 300:
            flash("Sign in again before applying a review.", "error")
            return redirect(url_for("login"), code=303)
        review = db().get_review(review_id)
        if not review:
            abort(404)
        scope = review["scope"]
        if scope.get("operation") != "restore":
            abort(409)
        context = db().review_context(scope.get("account_id"))
        if (
            not context
            or any(scope.get(k) != v for k, v in context.items())
            or scope.get("admin_generation") != int(session.get("_user_id", 0))
        ):
            abort(409)
        target = {
            "account_id": scope["account_id"],
            "card_id": scope["card_id"],
            "backup_id": scope["backup_id"],
        }
        try:
            run_id, _, busy = db().enqueue_reviewed(
                RunRequest(
                    str(uuid.uuid4()),
                    "manual",
                    "restore",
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

    from .oauth_routes import register_oauth

    register_oauth(app, db, settings)
