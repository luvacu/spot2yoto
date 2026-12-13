"""Fixed-provider PKCE authorization endpoints."""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import time
import uuid

import requests
from authlib.integrations.requests_client import OAuth2Session as OAuth2Client
from authlib.oauth2.rfc6749 import OAuth2Error
from flask import abort, flash, redirect, request, session, url_for
from flask_login import login_required

from spot2yoto.locks import FileLock, LockBusy
from spot2yoto.tokens import TOKEN_ENDPOINTS, TokenStore

PROVIDERS = {
    "spotify": (
        "https://accounts.spotify.com/authorize",
        "playlist-read-private playlist-read-collaborative",
    ),
    "yoto": (
        "https://login.yotoplay.com/authorize",
        "user:content:manage offline_access",
    ),
}


def register_oauth(app, db, settings):
    @app.post("/connections/<provider>/start")
    @login_required
    def oauth_start(provider):
        if provider not in PROVIDERS:
            abort(404)
        row = (
            db()
            .conn.execute(
                "SELECT client_id FROM provider_settings WHERE provider=?", (provider,)
            )
            .fetchone()
        )
        if not row:
            flash("Set the provider client ID first.", "error")
            return redirect(url_for("connections"), code=303)
        state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
        binding = session.setdefault("oauth_binding", secrets.token_urlsafe(32))
        previous_id = request.form.get("connection_id", "")
        generation = None
        if previous_id:
            previous = (
                db()
                .conn.execute(
                    "SELECT id, generation FROM connections WHERE id=? AND provider=? AND status != ?",
                    (previous_id, provider, "disconnected"),
                )
                .fetchone()
            )
            if not previous:
                abort(404)
            generation = previous["generation"]
        connection_id = str(uuid.uuid4())
        # Bound the signed cookie even when the user repeatedly abandons consent.
        for key in list(session):
            if key.startswith(("oauth_label_", "oauth_previous_", "oauth_client_")):
                session.pop(key)
        session["oauth_previous_" + connection_id] = previous_id
        session["oauth_client_" + connection_id] = row[0]
        callback = (
            settings.public_base_url.rstrip("/") + "/oauth/" + provider + "/callback"
        )
        c = db().conn
        c.execute(
            "DELETE FROM oauth_attempts WHERE expires_at < ? OR session_binding=?",
            (int(time.time()), binding),
        )
        c.execute(
            "INSERT INTO oauth_attempts VALUES(?,?,?,?,?,?,?,?)",
            (
                hashlib.sha256(state.encode()).hexdigest(),
                provider,
                binding,
                verifier,
                callback,
                connection_id,
                generation,
                int(time.time()) + 600,
            ),
        )
        c.commit()
        extra = {"audience": "https://api.yotoplay.com"} if provider == "yoto" else {}
        with OAuth2Client(
            client_id=row[0],
            redirect_uri=callback,
            scope=PROVIDERS[provider][1],
            code_challenge_method="S256",
            default_timeout=15,
        ) as client:
            authorization_url, _ = client.create_authorization_url(
                PROVIDERS[provider][0], state=state, code_verifier=verifier, **extra
            )
        return redirect(authorization_url, code=303)

    @app.get("/oauth/<provider>/callback")
    @login_required
    def oauth_callback(provider):
        if provider not in PROVIDERS:
            abort(404)
        state = request.args.get("state", "")
        if len(state) > 256:
            abort(400)
        digest = hashlib.sha256(state.encode()).hexdigest()
        c = db().conn
        with db().transaction():
            row = c.execute(
                "SELECT * FROM oauth_attempts WHERE state_digest=?", (digest,)
            ).fetchone()
            if row:
                c.execute("DELETE FROM oauth_attempts WHERE state_digest=?", (digest,))
        if (
            not row
            or row["provider"] != provider
            or row["expires_at"] < time.time()
            or not secrets.compare_digest(
                row["session_binding"], session.get("oauth_binding", "")
            )
        ):
            abort(400)
        previous_id = session.pop("oauth_previous_" + row["connection_id"], "")
        expected_client = session.pop("oauth_client_" + row["connection_id"], None)
        if request.args.get("error") or not request.args.get("code"):
            flash("Authorization was not completed.", "error")
            return redirect(url_for("connections"), code=303)
        setting = c.execute(
            "SELECT client_id FROM provider_settings WHERE provider=?", (provider,)
        ).fetchone()
        if not setting or setting[0] != expected_client:
            flash("Provider settings changed. Start authorization again.", "error")
            return redirect(url_for("connections"), code=303)
        try:
            with OAuth2Client(
                client_id=setting[0],
                redirect_uri=row["callback"],
                token_endpoint_auth_method="none",
                default_timeout=15,
            ) as client:
                token = client.fetch_token(
                    TOKEN_ENDPOINTS[provider],
                    code=request.args["code"],
                    code_verifier=row["verifier"],
                    allow_redirects=False,
                )
            if (
                not all(
                    isinstance(token.get(k), str) and token[k]
                    for k in ("access_token", "refresh_token")
                )
                or int(token.get("expires_in", 0)) <= 0
            ):
                raise ValueError
            scopes = set(str(token.get("scope", "")).split())
            if not set(PROVIDERS[provider][1].split()).issubset(scopes):
                raise ValueError
            data = {
                "provider": provider,
                "generation": 1,
                "access_token": token["access_token"],
                "refresh_token": token["refresh_token"],
                "expires_at": time.time() + int(token["expires_in"]),
                "scope": " ".join(sorted(scopes)),
            }
            with FileLock(settings.data_dir / "sync.lock", blocking=False):
                current_setting = c.execute(
                    "SELECT client_id FROM provider_settings WHERE provider=?",
                    (provider,),
                ).fetchone()
                if not current_setting or current_setting[0] != expected_client:
                    raise ValueError("Provider settings changed")
                store = TokenStore(settings.credentials_dir)
                with store.lock(row["connection_id"]):
                    store.save(row["connection_id"], data)
                    try:
                        with db().transaction():
                            if str(
                                c.execute(
                                    "SELECT session_generation FROM admin WHERE id=1"
                                ).fetchone()[0]
                            ) != session.get("_user_id"):
                                raise ValueError("Session expired")
                            if previous_id:
                                previous = c.execute(
                                    "SELECT label FROM connections WHERE id=? AND provider=? AND generation=? AND status != ?",
                                    (
                                        previous_id,
                                        provider,
                                        row["connection_generation"],
                                        "disconnected",
                                    ),
                                ).fetchone()
                                if not previous:
                                    raise ValueError("Connection changed")
                                label = previous["label"]
                                changed = c.execute(
                                    "UPDATE connections SET status=?,generation=generation+1 WHERE id=? AND provider=? AND generation=? AND status != ?",
                                    (
                                        "disconnected",
                                        previous_id,
                                        provider,
                                        row["connection_generation"],
                                        "disconnected",
                                    ),
                                ).rowcount
                                if not changed:
                                    raise ValueError("Connection changed")
                            else:
                                used = {
                                    item["label"].casefold()
                                    for item in c.execute(
                                        "SELECT label FROM connections WHERE provider=? AND status != ?",
                                        (provider, "disconnected"),
                                    )
                                }
                                base = "Spotify" if provider == "spotify" else "Yoto"
                                label = base
                                if label.casefold() in used:
                                    number = 2
                                    while f"{base} {number}".casefold() in used:
                                        number += 1
                                    label = f"{base} {number}"
                            c.execute(
                                "INSERT INTO connections(id,provider,label,generation,status,scopes,last_verified) VALUES(?,?,?,1,?,?,?)",
                                (
                                    row["connection_id"],
                                    provider,
                                    label,
                                    "connected",
                                    data["scope"],
                                    int(time.time()),
                                ),
                            )
                        if previous_id:
                            try:
                                with store.lock(previous_id):
                                    store.delete(previous_id)
                            except OSError:
                                pass
                    except Exception:
                        store.delete(row["connection_id"])
                        raise
        except (
            requests.RequestException,
            OAuth2Error,
            ValueError,
            KeyError,
            TypeError,
            LockBusy,
            sqlite3.IntegrityError,
        ):
            flash("Authorization could not be completed. Please try again.", "error")
            return redirect(url_for("connections"), code=303)
        flash("Connection added.")
        return redirect(url_for("connections"), code=303)

    @app.post("/connections/<connection_id>/disconnect")
    @login_required
    def disconnect(connection_id):
        c = db().conn
        row = c.execute(
            "SELECT * FROM connections WHERE id=? AND status != ?",
            (connection_id, "disconnected"),
        ).fetchone()
        if not row:
            abort(404)
        if request.form.get("confirm") != "yes":
            abort(400)
        if time.time() - session.get("recent_auth", 0) > 300:
            flash("Confirm your password before disconnecting.", "error")
            return redirect(url_for("security_settings"), code=303)
        try:
            with FileLock(settings.data_dir / "sync.lock", blocking=False):
                store = TokenStore(settings.credentials_dir)
                with store.lock(connection_id):
                    with db().transaction():
                        c.execute(
                            "UPDATE connections SET status=?,generation=generation+1 WHERE id=?",
                            ("disconnected", connection_id),
                        )
                        c.execute(
                            "DELETE FROM oauth_attempts WHERE connection_id=?",
                            (connection_id,),
                        )
                    store.delete(connection_id)
        except LockBusy:
            abort(409)
        return redirect(url_for("connections"), code=303)
