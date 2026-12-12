"""Private credential storage and coordinated refresh."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

import httpx

from spot2yoto.exceptions import AuthError

TOKEN_ENDPOINTS = {
    "spotify": "https://accounts.spotify.com/api/token",
    "yoto": "https://login.yotoplay.com/oauth/token",
}


def _identifier(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise AuthError("Invalid connection identifier") from exc


class TokenStore:
    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.directory.is_symlink() or not self.directory.is_dir():
            raise AuthError("Invalid credentials directory")
        os.chmod(self.directory, 0o700)

    def _path(self, connection_id: str) -> Path:
        return self.directory / (_identifier(connection_id) + ".json")

    @contextmanager
    def lock(self, connection_id: str):
        path = self.directory / (_identifier(connection_id) + ".lock")
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def load(self, connection_id: str) -> dict:
        try:
            fd = os.open(
                self._path(connection_id), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            )
            with os.fdopen(fd, "r") as stream:
                data = json.load(stream)
            if not isinstance(data, dict) or not data.get("access_token"):
                raise ValueError
            return data
        except (OSError, ValueError) as exc:
            raise AuthError("Credentials unavailable; reconnect the account") from exc

    def save(self, connection_id: str, data: dict) -> None:
        path = self._path(connection_id)
        fd, name = tempfile.mkstemp(prefix=".token-", dir=self.directory)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as stream:
                json.dump(data, stream, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, path)
            dirfd = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(dirfd)
            finally:
                os.close(dirfd)
        finally:
            if os.path.exists(name):
                os.unlink(name)

    def delete(self, connection_id: str) -> None:
        self._path(connection_id).unlink(missing_ok=True)


def reconcile_credentials(settings, db):
    """Remove orphaned or disconnected token files after an interrupted mutation.

    The shared sync lock prevents racing a connection update; credential locks
    serialize with refreshes. Active and reconnect-required records are retained.
    """
    from spot2yoto.locks import FileLock, LockBusy

    store = TokenStore(settings.credentials_dir)
    try:
        with FileLock(settings.data_dir / "sync.lock", blocking=False):
            for path in store.directory.glob("*.json"):
                try:
                    connection_id = _identifier(path.stem)
                    if path.name != connection_id + ".json":
                        continue
                except AuthError:
                    continue
                with store.lock(connection_id):
                    row = db.conn.execute(
                        "SELECT status FROM connections WHERE id=?", (connection_id,)
                    ).fetchone()
                    if not row or row["status"] == "disconnected":
                        store.delete(connection_id)
    except LockBusy:
        # A later web start can retry; never interfere with a running sync.
        return False
    return True


class Credentials:
    def __init__(self, settings, db):
        self.settings, self.db = settings, db
        self.store = TokenStore(settings.credentials_dir)

    def connections(self, provider: str) -> list[dict]:
        return [
            dict(row)
            for row in self.db.conn.execute(
                "SELECT id, label, status FROM connections WHERE provider = ? AND status != 'disconnected' ORDER BY label",
                (provider,),
            )
        ]

    def access_token(self, connection_id: str, force_refresh: bool = False) -> str:
        connection_id = _identifier(connection_id)
        previous_token = None
        if force_refresh:
            previous_token = self.store.load(connection_id).get("access_token")
        with self.store.lock(connection_id):
            row = self.db.conn.execute(
                "SELECT provider, generation, status FROM connections WHERE id = ?",
                (connection_id,),
            ).fetchone()
            if not row or row["status"] != "connected":
                raise AuthError("Connection requires authorization")
            data = self.store.load(connection_id)
            if (
                data.get("provider") != row["provider"]
                or data.get("generation") != row["generation"]
            ):
                raise AuthError("Connection credentials are stale; reconnect")
            if (not force_refresh or data["access_token"] != previous_token) and float(
                data.get("expires_at", 0)
            ) > time.time() + 60:
                return data["access_token"]
            setting = self.db.conn.execute(
                "SELECT client_id, cooldown_until FROM provider_settings WHERE provider = ?",
                (row["provider"],),
            ).fetchone()
            if (
                setting
                and setting["cooldown_until"]
                and setting["cooldown_until"] > time.time()
            ):
                raise AuthError("Provider is rate limited; try again later")
            if not setting or not data.get("refresh_token"):
                raise AuthError("Connection requires authorization")
            try:
                response = httpx.post(
                    TOKEN_ENDPOINTS[row["provider"]],
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": data["refresh_token"],
                        "client_id": setting["client_id"],
                    },
                    timeout=15.0,
                    follow_redirects=False,
                )
                if response.status_code == 429:
                    retry = response.headers.get("Retry-After", "60")
                    delay = min(max(int(retry) if retry.isdigit() else 60, 1), 86400)
                    self.db.conn.execute(
                        "UPDATE provider_settings SET cooldown_until=? WHERE provider=?",
                        (int(time.time()) + delay, row["provider"]),
                    )
                    raise AuthError("Provider is rate limited; try again later")
                if response.status_code in (400, 401, 403):
                    self.db.conn.execute(
                        "UPDATE connections SET status=? WHERE id=? AND generation=?",
                        ("reconnect_required", connection_id, row["generation"]),
                    )
                    raise AuthError("Connection requires authorization")
                response.raise_for_status()
                result = response.json()
                if (
                    not isinstance(result.get("access_token"), str)
                    or not result["access_token"]
                ):
                    raise ValueError
                lifetime = int(result.get("expires_in", 3600))
                if lifetime <= 0:
                    raise ValueError
            except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
                raise AuthError("Unable to refresh provider credentials") from exc
            data.update(
                access_token=result["access_token"], expires_at=time.time() + lifetime
            )
            if result.get("refresh_token"):
                data["refresh_token"] = result["refresh_token"]
            self.store.save(connection_id, data)
            return data["access_token"]
