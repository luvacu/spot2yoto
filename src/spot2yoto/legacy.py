"""Import public configuration and archive a stopped v0 database.

Old token files have no trustworthy account, scope or client binding. Only
count them. The administrator explicitly reconnects via consent in the UI.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing, contextmanager
from itertools import zip_longest
from pathlib import Path

import yaml

from .locks import FileLock, LockBusy

_COLUMNS = {
    "card_state": {"mapping_name", "playlist_snapshot_id", "last_synced_at"},
    "sync_state": {
        "spotify_track_id",
        "mapping_name",
        "file_sha256",
        "transcoded_sha256",
        "position",
    },
    "media_cache": {"source_url", "media_id", "media_type"},
}
_OPTIONAL = {"duration", "file_size", "channels", "format"}


def _check(path: Path, *, directory=False, limit=65536):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not expected(info.st_mode)
        or info.st_uid not in (0, os.getuid())
        or info.st_mode & stat.S_IWOTH
        or (not directory and (info.st_size > limit or info.st_nlink != 1))
    ):
        raise ValueError("Check legacy file types, owner, permissions and sizes.")
    return True


def _eligible(db):
    if db.conn.execute("SELECT 1 FROM metadata WHERE key='legacy_import'").fetchone():
        raise ValueError(
            "Legacy import already completed. You can unmount the legacy folder."
        )
    if (
        db.read_schedule()["enabled"]
        or any(
            db.conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone()
            for table in (
                "connections",
                "provider_settings",
                "runs",
                "confirmed_cards",
                "oauth_attempts",
            )
        )
        or db.conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE name LIKE 'legacy_%'"
        ).fetchone()
    ):
        raise ValueError("Import requires a fresh installation with scheduling paused.")


@contextmanager
def _source(settings):
    root = settings.legacy_dir
    try:
        if not _check(root, directory=True):
            raise ValueError(
                "Mount a private read-only legacy folder to import the old installation."
            )
        ids = {}
        config = root / "config.yaml"
        if _check(config):
            value = yaml.safe_load(config.read_text(encoding="utf-8"))
            if not isinstance(value, dict):
                raise ValueError("Invalid legacy configuration.")
            for provider in ("spotify", "yoto"):
                section = value.get(provider, {})
                if not isinstance(section, dict):
                    raise ValueError("Invalid provider configuration.")  # noqa: TRY004 - malformed input is a validation failure
                client = section.get("client_id")
                if client:
                    if not isinstance(client, str) or not re.fullmatch(
                        r"[A-Za-z0-9_-]{1,256}", client
                    ):
                        raise ValueError("Invalid legacy client ID.")
                    ids[provider] = client
        tokens = [root / "tokens.json", root / ".spotify_cache"]
        if _check(root / "tokens", directory=True):
            for file in (root / "tokens").glob("*.json"):
                if len(tokens) >= 102:
                    raise ValueError("Too many legacy credentials.")
                tokens.append(file)
        info = {
            "providers": list(ids),
            "rows": 0,
            "tokens": sum(_check(p) for p in tokens),
        }
        path = root / "state.db"
        if not _check(path, limit=256 * 1024**2):
            if not ids:
                raise ValueError(
                    "No compatible legacy configuration or database found."
                )
            yield info, ids, None
            return
        if any(
            (root / ("state.db" + ext)).exists() for ext in ("-wal", "-shm", "-journal")
        ):
            raise ValueError("Use a consistent backup from a stopped installation.")
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as src:
            src.execute("PRAGMA trusted_schema=OFF")
            src.execute("PRAGMA query_only=ON")
            tables = {
                r[0]
                for r in src.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table'"
                )
            }
            if (
                src.execute("PRAGMA user_version").fetchone()[0]
                or tables != _COLUMNS.keys()
                or src.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type IN ('trigger','view') OR sql LIKE 'CREATE VIRTUAL%'"
                ).fetchone()
                or src.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            ):
                raise ValueError("Unrecognized legacy database.")
            for table, required in _COLUMNS.items():
                fields = {r[1] for r in src.execute(f"PRAGMA table_info({table})")}
                optional = _OPTIONAL if table == "sync_state" else set()
                if not required <= fields <= required | optional:
                    raise ValueError("Unsupported legacy columns.")
                info["rows"] += src.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[
                    0
                ]
            yield info, ids, src
    except (OSError, sqlite3.Error, yaml.YAMLError, UnicodeError, RecursionError):
        raise ValueError(
            "Check legacy backup integrity, access and free space."
        ) from None


def inspect_legacy(settings, db):
    _eligible(db)
    with _source(settings) as (info, _, _src):
        return info


def import_legacy(settings, db):
    try:
        with (
            FileLock(settings.data_dir / "sync.lock", blocking=False),
            _source(settings) as (info, ids, src),
        ):
            _eligible(db)
            if src is not None:
                dest = settings.data_dir / "legacy-v0.db.bak"
                if dest.exists():
                    # An interrupted import may have committed the archive only.
                    with closing(
                        sqlite3.connect(dest.as_uri() + "?mode=ro", uri=True)
                    ) as prior:
                        prior.execute("PRAGMA trusted_schema=OFF")
                        for table in _COLUMNS:
                            query = f"SELECT * FROM {table} ORDER BY rowid"
                            if any(
                                a != b
                                for a, b in zip_longest(
                                    src.execute(query), prior.execute(query)
                                )
                            ):
                                raise ValueError(
                                    "An existing archive differs. Check the original backup."
                                )
                else:
                    if (
                        shutil.disk_usage(settings.data_dir).free
                        < (settings.legacy_dir / "state.db").stat().st_size + 1048576
                    ):
                        raise ValueError("Insufficient space for archive.")
                    with tempfile.NamedTemporaryFile(
                        dir=settings.data_dir, delete=False
                    ) as tmp:
                        temp = Path(tmp.name)
                    try:
                        with closing(sqlite3.connect(temp)) as target:
                            src.backup(target)
                            if (
                                target.execute("PRAGMA integrity_check").fetchone()[0]
                                != "ok"
                            ):
                                raise ValueError("Archive verification failed.")
                        os.link(temp, dest)
                    finally:
                        temp.unlink(missing_ok=True)
            with db.transaction():
                _eligible(db)
                db.conn.executemany(
                    "INSERT INTO provider_settings(provider,client_id) VALUES(?,?)",
                    ids.items(),
                )
                db.conn.execute(
                    "INSERT INTO metadata VALUES('legacy_import',?)",
                    (json.dumps(info),),
                )
            return info
    except LockBusy:
        raise ValueError(
            "The worker is busy. Try again after the run finishes."
        ) from None
