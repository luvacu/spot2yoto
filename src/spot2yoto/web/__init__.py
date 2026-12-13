"""Browser application and single-administrator authentication."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import stat
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from flask import (
    Flask,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_login import (
    LoginManager,
    UserMixin,
    login_required,
    login_user,
    logout_user,
)
from flask_wtf.csrf import CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

from spot2yoto.config import Settings
from spot2yoto.state import StateDB


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _new_recovery():
    return secrets.token_urlsafe(32)


def _password():
    value = request.form.get("password", "")
    if (
        len(value) < 14
        or len(value) > 1024
        or value != request.form.get("password_confirm")
    ):
        raise ValueError(
            "Use a passphrase of at least 14 characters and repeat it exactly."
        )
    return value


def _read_code(path: Path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd) as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 1024:
                return None
            value = stream.read(1025).strip()
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        if (
            len(raw) < 32
            or len(set(raw)) < 12
            or not re.fullmatch(r"[A-Za-z0-9_-]+", value)
        ):
            return None
        return value
    except (OSError, ValueError, UnicodeError):
        return None


def _key(directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or not directory.is_dir():
        raise RuntimeError("Invalid web signing directory")
    os.chmod(directory, 0o700)
    path = directory / "session.key"
    try:
        fd = os.open(
            path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "wb") as stream:
            stream.write(secrets.token_bytes(32))
            stream.flush()
            os.fsync(stream.fileno())
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise RuntimeError("Invalid web signing key permissions")
        key = stream.read(1024)
    if len(key) != 32:
        raise RuntimeError("Invalid web signing key")
    return key


class Admin(UserMixin):
    def __init__(self, generation):
        self.id = str(generation)


def create_app(settings=None):
    settings = settings or Settings.load()
    app = Flask(__name__)
    app.secret_key = _key(settings.web_private_dir)
    origin = settings.public_base_url.rstrip("/")
    parsed = urlsplit(origin)
    localhost_alias = None
    if (
        parsed.scheme == "http"
        and parsed.hostname == "127.0.0.1"
        and not settings.trusted_proxy
    ):
        localhost_alias = (
            f"http://localhost:{parsed.port}" if parsed.port else "http://localhost"
        )
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=parsed.scheme == "https",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
        MAX_CONTENT_LENGTH=64 * 1024,
        TRUSTED_HOSTS=[parsed.netloc] + (["localhost"] if localhost_alias else []),
        SESSION_REFRESH_EACH_REQUEST=False,
        WTF_CSRF_SSL_STRICT=False,  # exact Origin enforced for all POSTs below
    )
    if settings.trusted_proxy:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    from . import presentation

    presentation.install(app)

    @app.context_processor
    def common_context():
        return {"now": int(time.time())}

    CSRFProtect(app)
    limiter = Limiter(
        get_remote_address, app=app, default_limits=[], storage_uri="memory://"
    )
    global_auth_limit = limiter.shared_limit(
        "100 per hour", scope="auth", key_func=lambda: "global"
    )
    login = LoginManager(app)
    login.login_view = "login"
    app.extensions["spot2yoto_settings"] = settings
    from spot2yoto.tokens import reconcile_credentials

    with StateDB(settings.db_path) as startup_db:
        cleanup_pending = {"value": not reconcile_credentials(settings, startup_db)}

    def db():
        if "state_db" not in g:
            g.state_db = StateDB(settings.db_path)
        return g.state_db

    app.extensions["spot2yoto_db"] = db

    @app.teardown_appcontext
    def close_db(_error):
        state = g.pop("state_db", None)
        if state is not None:
            state.close()

    @login.unauthorized_handler
    def unauthorized():
        # Never put OAuth query strings into next parameters or a login redirect.
        if (
            request.path == "/status"
            or request.path.endswith("/events")
            or request.accept_mimetypes.best == "application/json"
        ):
            return {"error": "authentication_required"}, 401
        return redirect(url_for("login"))

    @login.user_loader
    def load_user(identifier):
        row = (
            db()
            .conn.execute("SELECT session_generation FROM admin WHERE id=1")
            .fetchone()
        )
        if row and hmac.compare_digest(str(row["session_generation"]), identifier):
            return Admin(row["session_generation"])
        return None

    @app.before_request
    def origin_check():
        if localhost_alias and urlsplit(request.host_url).hostname == "localhost":
            if (
                request.host_url.rstrip("/") == localhost_alias
                and request.method in ("GET", "HEAD")
                and request.path == "/"
            ):
                return redirect(origin + "/", code=302)
            abort(400)
        if (
            request.endpoint not in ("live", "ready")
            and request.host_url.rstrip("/") != origin
        ):
            abort(400)
        if request.method == "POST":
            supplied = request.headers.get("Origin")
            if supplied and supplied != origin:
                abort(403)
            if not supplied:
                referer = request.headers.get("Referer")
                if referer:
                    p = urlsplit(referer)
                    if f"{p.scheme}://{p.netloc}" != origin:
                        abort(403)
                elif app.config["WTF_CSRF_ENABLED"] or request.headers.get(
                    "Sec-Fetch-Site"
                ) not in (None, "same-origin", "none"):
                    abort(403)

    @app.before_request
    def retry_credential_cleanup():
        if cleanup_pending["value"] and reconcile_credentials(settings, db()):
            cleanup_pending["value"] = False

    @app.after_request
    def security(response):
        response.headers.update(
            {
                "Content-Security-Policy": "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
                "X-Content-Type-Options": "nosniff",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer"
                if request.path.startswith("/oauth/")
                else "same-origin",
                "Cache-Control": "no-store",
            }
        )
        return response

    @app.get("/health/live")
    def live():
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready():
        try:
            db().conn.execute("SELECT 1").fetchone()
        except (sqlite3.Error, OSError):
            return {"status": "unavailable"}, 503
        return {"status": "ok"}

    @app.route("/setup", methods=["GET", "POST"])
    @limiter.limit("10 per minute; 30 per hour")
    @global_auth_limit
    def setup():
        if db().conn.execute("SELECT 1 FROM admin WHERE id=1").fetchone():
            abort(404)
        if request.method == "POST":
            code = _read_code(settings.setup_dir / "claim.txt")
            if not code or not hmac.compare_digest(
                _digest(code), _digest(request.form.get("claim_code", ""))
            ):
                flash("Setup could not be completed.", "error")
            else:
                try:
                    password = _password()
                    recovery = _new_recovery()
                    conn = db().conn
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        "INSERT INTO admin(id,password_hash,recovery_digest,session_generation,claim_digest) VALUES(1,?,?,1,?)",
                        (
                            generate_password_hash(password, method="scrypt"),
                            _digest(recovery),
                            _digest(code),
                        ),
                    )
                    conn.commit()
                    session.clear()
                    login_user(Admin(1))
                    session.permanent = True
                    session["recent_auth"] = int(time.time())
                    return render_template("recovery_code.html", recovery_code=recovery)
                except ValueError as exc:
                    db().conn.rollback()
                    flash(str(exc), "error")
                except (sqlite3.Error, OSError):
                    db().conn.rollback()
                    flash("Setup could not be completed.", "error")
        return render_template("setup.html")

    @app.route("/login", methods=["GET", "POST"])
    @limiter.limit("10 per minute; 30 per hour")
    @global_auth_limit
    def login_page():
        if not db().conn.execute("SELECT 1 FROM admin WHERE id=1").fetchone():
            return redirect(url_for("setup"), code=303)
        if request.method == "POST":
            row = (
                db()
                .conn.execute(
                    "SELECT password_hash, session_generation FROM admin WHERE id=1"
                )
                .fetchone()
            )
            if check_password_hash(
                row["password_hash"], request.form.get("password", "")
            ):
                session.clear()
                login_user(Admin(row["session_generation"]))
                session.permanent = True
                session["recent_auth"] = int(time.time())
                return redirect(url_for("overview"), code=303)
            flash("Login failed.", "error")
        return render_template("login.html")

    app.add_url_rule(
        "/login", endpoint="login", view_func=login_page, methods=["GET", "POST"]
    )

    @app.post("/logout")
    @login_required
    def logout():
        logout_user()
        session.clear()
        return redirect(url_for("login"), code=303)

    @app.route("/recover", methods=["GET", "POST"])
    @limiter.limit("5 per minute; 20 per hour")
    @global_auth_limit
    def recover():
        if request.method == "POST":
            try:
                password = _password()
                supplied = request.form.get("recovery_code", "")
                conn = db().conn
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT recovery_digest, claim_digest FROM admin WHERE id=1"
                ).fetchone()
                file_code = _read_code(settings.setup_dir / "recover.txt")
                digest = _digest(supplied)
                valid = row and hmac.compare_digest(digest, row["recovery_digest"])
                if (
                    not valid
                    and row
                    and file_code
                    and not hmac.compare_digest(digest, row["claim_digest"])
                    and hmac.compare_digest(_digest(file_code), digest)
                ):
                    used = conn.execute(
                        "SELECT 1 FROM consumed_recovery_files WHERE digest=?",
                        (digest,),
                    ).fetchone()
                    valid = not used
                    if valid:
                        conn.execute(
                            "INSERT INTO consumed_recovery_files(digest) VALUES(?)",
                            (digest,),
                        )
                if not valid:
                    conn.rollback()
                    flash("Recovery could not be completed.", "error")
                else:
                    recovery = _new_recovery()
                    conn.execute(
                        "UPDATE admin SET password_hash=?, recovery_digest=?, session_generation=session_generation+1 WHERE id=1",
                        (
                            generate_password_hash(password, method="scrypt"),
                            _digest(recovery),
                        ),
                    )
                    conn.execute("DELETE FROM oauth_attempts")
                    conn.commit()
                    session.clear()
                    return render_template("recovery_code.html", recovery_code=recovery)
            except ValueError as exc:
                db().conn.rollback()
                flash(str(exc), "error")
        return render_template("recover.html")

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(409)
    @app.errorhandler(429)
    def safe_error(error):
        # Bad Host must never cause secondary URL generation or redirects.
        messages = {
            400: "Invalid or expired request",
            403: "Access denied",
            404: "Page unavailable",
            409: "The request conflicts with a more recent change",
            429: "Too many attempts. Try again later",
        }
        return render_template(
            "error.html", status=error.code, message=messages[error.code]
        ), error.code

    from .routes import register_routes

    register_routes(app, db, settings, limiter, global_auth_limit)
    return app
