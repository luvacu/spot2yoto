"""Versioned SQLite initialization and preservation of legacy data."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

from .locks import FileLock

VERSION = 3
LEGACY = {"card_state", "sync_state", "media_cache"}
SPOTIFY_TRACKS = """CREATE TABLE spotify_tracks (
    track_id TEXT PRIMARY KEY NOT NULL,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    youtube_video_id TEXT,
    youtube_override_id TEXT
)"""
TRACK_DURATION_APPROVALS = """CREATE TABLE track_duration_approvals (
    track_id TEXT NOT NULL REFERENCES spotify_tracks(track_id) ON DELETE CASCADE,
    youtube_video_id TEXT NOT NULL,
    duration_ms INTEGER NOT NULL CHECK(duration_ms > 0),
    PRIMARY KEY (track_id, youtube_video_id)
)"""
SCHEMA = [
    "CREATE TABLE connections(id TEXT PRIMARY KEY, provider TEXT NOT NULL, label TEXT NOT NULL, external_id TEXT, generation INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL, scopes TEXT NOT NULL DEFAULT '', last_verified INTEGER, safe_error TEXT)",
    "CREATE UNIQUE INDEX active_label ON connections(provider,label) WHERE status != 'disconnected'",
    "CREATE UNIQUE INDEX one_spotify ON connections(provider) WHERE provider='spotify' AND status != 'disconnected'",
    "CREATE TABLE provider_settings(provider TEXT PRIMARY KEY, client_id TEXT NOT NULL DEFAULT '', revision INTEGER NOT NULL DEFAULT 0, cooldown_until INTEGER, last_change INTEGER)",
    "CREATE TABLE schedule(id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL DEFAULT 0, interval_hours INTEGER NOT NULL DEFAULT 6, next_due INTEGER, revision INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL DEFAULT 0)",
    "INSERT INTO schedule(id) VALUES(1)",
    "CREATE TABLE worker_status(id INTEGER PRIMARY KEY CHECK(id=1), instance_id TEXT, started_at INTEGER, heartbeat INTEGER, last_progress INTEGER, active_run_id TEXT, release_version TEXT)",
    "INSERT INTO worker_status(id) VALUES(1)",
    "CREATE TABLE runs(id TEXT PRIMARY KEY, trigger TEXT NOT NULL, mode TEXT NOT NULL, target TEXT NOT NULL, review_id TEXT, requested_at INTEGER NOT NULL, started_at INTEGER, finished_at INTEGER, status TEXT NOT NULL, counts TEXT NOT NULL DEFAULT '{}', reason TEXT, retry_at INTEGER, schedule_revision INTEGER)",
    "CREATE UNIQUE INDEX one_active_run ON runs((1)) WHERE status IN ('queued','running')",
    "CREATE INDEX run_history ON runs(requested_at DESC,id DESC)",
    "CREATE TABLE run_accounts(run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE, connection_id TEXT NOT NULL, outcome TEXT NOT NULL, data TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(run_id,connection_id))",
    "CREATE TABLE run_cards(run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE, connection_id TEXT NOT NULL, card_id TEXT NOT NULL, outcome TEXT NOT NULL, data TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(run_id,connection_id,card_id))",
    "CREATE TABLE run_events(run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE, sequence INTEGER NOT NULL, timestamp INTEGER NOT NULL, severity TEXT NOT NULL, code TEXT NOT NULL, fields TEXT NOT NULL, PRIMARY KEY(run_id,sequence))",
    "CREATE TABLE discovered_cards(connection_id TEXT NOT NULL, card_id TEXT NOT NULL, title TEXT NOT NULL, playlist_ids TEXT NOT NULL, observed_at INTEGER NOT NULL, PRIMARY KEY(connection_id,card_id))",
    "CREATE TABLE confirmed_cards(connection_id TEXT NOT NULL, card_id TEXT NOT NULL, input_fingerprint TEXT, remote_fingerprint TEXT, manifest_version INTEGER NOT NULL DEFAULT 1, confirmed_at INTEGER NOT NULL, data TEXT NOT NULL DEFAULT '{}', PRIMARY KEY(connection_id,card_id))",
    "CREATE TABLE confirmed_tracks(connection_id TEXT NOT NULL, card_id TEXT NOT NULL, track_id TEXT NOT NULL, position INTEGER NOT NULL, data TEXT NOT NULL, PRIMARY KEY(connection_id,card_id,track_id), UNIQUE(connection_id,card_id,position), FOREIGN KEY(connection_id,card_id) REFERENCES confirmed_cards(connection_id,card_id) ON DELETE CASCADE)",
    "CREATE TABLE staged_audio(connection_id TEXT NOT NULL, track_id TEXT NOT NULL, recipe TEXT NOT NULL, metadata TEXT NOT NULL, PRIMARY KEY(connection_id,track_id,recipe))",
    "CREATE TABLE artwork_cache(connection_id TEXT NOT NULL, source_id TEXT NOT NULL, kind TEXT NOT NULL, metadata TEXT NOT NULL, PRIMARY KEY(connection_id,source_id,kind))",
    "CREATE TABLE card_writes(id TEXT PRIMARY KEY, connection_id TEXT NOT NULL, card_id TEXT NOT NULL, operation TEXT NOT NULL, run_id TEXT, created_at INTEGER NOT NULL, confirmed_at INTEGER, before_json TEXT NOT NULL, intended_json TEXT NOT NULL, local_state TEXT NOT NULL, before_hash TEXT NOT NULL, intended_hash TEXT NOT NULL, status TEXT NOT NULL, reconciliation TEXT)",
    "CREATE UNIQUE INDEX one_unresolved_write ON card_writes(connection_id,card_id) WHERE status='prepared'",
    "CREATE TABLE admin(id INTEGER PRIMARY KEY CHECK(id=1), password_hash TEXT NOT NULL, recovery_digest TEXT NOT NULL, session_generation INTEGER NOT NULL DEFAULT 1, claim_digest TEXT NOT NULL)",
    "CREATE TABLE consumed_recovery_files(digest TEXT PRIMARY KEY)",
    "CREATE TABLE oauth_attempts(state_digest TEXT PRIMARY KEY, provider TEXT NOT NULL, session_binding TEXT NOT NULL, verifier TEXT NOT NULL, callback TEXT NOT NULL, connection_id TEXT, connection_generation INTEGER, expires_at INTEGER NOT NULL)",
    "CREATE TABLE reviews(id TEXT PRIMARY KEY, scope TEXT NOT NULL, expires_at INTEGER NOT NULL, consumed INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    SPOTIFY_TRACKS,
    TRACK_DURATION_APPROVALS,
]


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=5, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA synchronous=FULL")
    return conn


def _upgrade_to_v2(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(SPOTIFY_TRACKS)
        conn.execute(
            """INSERT OR IGNORE INTO spotify_tracks(track_id,title,artist)
               SELECT t.track_id, COALESCE(json_extract(t.data,'$.title'),''),
                      COALESCE(json_extract(t.data,'$.artist'),'')
               FROM confirmed_tracks t JOIN confirmed_cards c USING(connection_id,card_id)
               ORDER BY c.confirmed_at DESC, t.rowid DESC"""
        )
        conn.execute(
            """INSERT OR IGNORE INTO spotify_tracks(track_id,title,artist)
               SELECT json_extract(track.value,'$.track_id'),
                      COALESCE(json_extract(track.value,'$.title'),''),
                      COALESCE(json_extract(track.value,'$.artist'),'')
               FROM card_writes w, json_each(w.local_state,'$.tracks') track
               WHERE json_extract(track.value,'$.track_id') IS NOT NULL
               ORDER BY w.created_at DESC, w.rowid DESC"""
        )
        conn.execute(
            """INSERT OR IGNORE INTO spotify_tracks(track_id,title,artist)
               SELECT track_id, '', '' FROM staged_audio"""
        )
        conn.execute("PRAGMA user_version=2")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _upgrade_to_v3(conn):
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(TRACK_DURATION_APPROVALS)
        conn.execute("PRAGMA user_version=3")
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def initialize(path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with FileLock(path.with_suffix(path.suffix + ".migration.lock")):
        existed = path.exists() and path.stat().st_size > 0
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        conn = connect(path)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > VERSION:
                raise RuntimeError("Database schema is newer than this application")
            if version in (1, 2, VERSION):
                tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                required = {
                    "connections",
                    "provider_settings",
                    "schedule",
                    "worker_status",
                    "runs",
                    "run_events",
                    "confirmed_cards",
                    "confirmed_tracks",
                    "staged_audio",
                    "card_writes",
                    "admin",
                    "oauth_attempts",
                    "reviews",
                }
                if version >= 2:
                    required.add("spotify_tracks")
                if version >= 3:
                    required.add("track_duration_approvals")
                if (
                    not required.issubset(tables)
                    or conn.execute("PRAGMA foreign_key_check").fetchone() is not None
                ):
                    raise RuntimeError("Invalid database schema")
                if version == 1:
                    _upgrade_to_v2(conn)
                if version < 3:
                    _upgrade_to_v3(conn)
                return
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            if tables and not tables.issubset(LEGACY):
                raise RuntimeError("Unrecognized database schema")
            if tables and tables != LEGACY:
                raise RuntimeError("Incomplete legacy database schema")
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("Database integrity check failed")
            if tables:
                required = {
                    "card_state": {
                        "mapping_name",
                        "playlist_snapshot_id",
                        "last_synced_at",
                    },
                    "sync_state": {"spotify_track_id", "mapping_name"},
                    "media_cache": {"source_url", "media_id", "media_type"},
                }
                for name, columns in required.items():
                    actual = {
                        row["name"]
                        for row in conn.execute(f"PRAGMA table_info({name})")
                    }
                    if not columns.issubset(actual):
                        raise RuntimeError("Unrecognized legacy database schema")
            if existed and tables:
                backup_path = path.with_suffix(path.suffix + ".v0.bak")
                if shutil.disk_usage(path.parent).free < path.stat().st_size * 2:
                    raise RuntimeError("Insufficient space for database backup")
                fd, temporary = tempfile.mkstemp(
                    prefix=".state-backup-", dir=path.parent
                )
                os.close(fd)
                try:
                    backup = sqlite3.connect(temporary)
                    try:
                        conn.backup(backup)
                        if (
                            backup.execute("PRAGMA integrity_check").fetchone()[0]
                            != "ok"
                        ):
                            raise RuntimeError("Database backup integrity check failed")
                    finally:
                        backup.close()
                    os.chmod(temporary, 0o600)
                    os.replace(temporary, backup_path)
                    directory = os.open(path.parent, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
            conn.execute("BEGIN IMMEDIATE")
            try:
                for name in sorted(tables):
                    conn.execute(f"ALTER TABLE {name} RENAME TO legacy_{name}")
                for statement in SCHEMA:
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version={VERSION}")
                if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise RuntimeError("Database foreign key check failed")
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            os.chmod(path, 0o600)
        finally:
            conn.close()
