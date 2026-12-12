"""Durable state, run queue and account-scoped publication journal."""

from __future__ import annotations

import json
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .migrations import connect, initialize

DEFAULT_STATE_PATH = Path("~/.local/share/spot2yoto/state.db").expanduser()


def _json(value: Any) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(data.encode()) > 2_000_000:
        raise ValueError("Stored data exceeds size limit")
    return data


class StateDB:
    def __init__(self, path: Path | None = None):
        self.path = Path(path or DEFAULT_STATE_PATH)
        initialize(self.path)
        self.conn = connect(self.path)
        self._conn = self.conn

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()

    @contextmanager
    def transaction(self):
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

    def get_confirmed_card(self, connection_id, card_id):
        row = self.conn.execute(
            "SELECT * FROM confirmed_cards WHERE connection_id=? AND card_id=?",
            (connection_id, card_id),
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        result.update(json.loads(result.pop("data")))
        return result

    def get_confirmed_tracks(self, connection_id, card_id):
        rows = self.conn.execute(
            "SELECT data FROM confirmed_tracks WHERE connection_id=? AND card_id=? ORDER BY position",
            (connection_id, card_id),
        )
        return [json.loads(row[0]) for row in rows]

    def get_staged_audio(self, connection_id, track_id, recipe):
        row = self.conn.execute(
            "SELECT metadata FROM staged_audio WHERE connection_id=? AND track_id=? AND recipe=?",
            (connection_id, track_id, recipe),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def stage_media(self, connection_id, track_id, recipe, metadata):
        self.conn.execute(
            "INSERT INTO staged_audio VALUES(?,?,?,?) ON CONFLICT(connection_id,track_id,recipe) DO UPDATE SET metadata=excluded.metadata",
            (connection_id, track_id, recipe, _json(metadata)),
        )

    def get_artwork(self, connection_id, kind, source):
        row = self.conn.execute(
            "SELECT metadata FROM artwork_cache WHERE connection_id=? AND kind=? AND source_id=?",
            (connection_id, kind, source),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def stage_artwork(self, connection_id, kind, source, value):
        if kind not in {"cover", "icon"}:
            raise ValueError("Invalid artwork kind")
        self.conn.execute(
            "INSERT INTO artwork_cache VALUES(?,?,?,?) ON CONFLICT(connection_id,source_id,kind) DO UPDATE SET metadata=excluded.metadata",
            (connection_id, source, kind, _json(value)),
        )

    def get_cooldown(self, provider):
        row = self.conn.execute(
            "SELECT cooldown_until FROM provider_settings WHERE provider=?", (provider,)
        ).fetchone()
        return row[0] if row else None

    def set_cooldown(self, provider, until):
        self.conn.execute(
            "INSERT INTO provider_settings(provider,cooldown_until) VALUES(?,?) ON CONFLICT(provider) DO UPDATE SET cooldown_until=excluded.cooldown_until",
            (provider, until),
        )

    def list_discoveries(self, connection_id):
        rows = self.conn.execute(
            "SELECT * FROM discovered_cards WHERE connection_id=?", (connection_id,)
        )
        result = []
        for row in rows:
            item = dict(row)
            item["playlist_ids"] = json.loads(item["playlist_ids"])
            result.append(item)
        return result

    def record_discovery(
        self, connection_id, card_id, title, playlist_ids, observed_at
    ):
        self.conn.execute(
            "INSERT INTO discovered_cards VALUES(?,?,?,?,?) ON CONFLICT(connection_id,card_id) DO UPDATE SET title=excluded.title, playlist_ids=excluded.playlist_ids, observed_at=excluded.observed_at",
            (connection_id, card_id, title[:500], _json(playlist_ids), observed_at),
        )

    def prepare_write(
        self,
        connection_id,
        card_id,
        run_id,
        operation,
        before,
        intended,
        local_state,
        before_hash,
        intended_hash,
    ):
        write_id = str(uuid.uuid4())
        with self.transaction():
            self.conn.execute(
                "INSERT INTO card_writes(id,connection_id,card_id,operation,run_id,created_at,before_json,intended_json,local_state,before_hash,intended_hash,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    write_id,
                    connection_id,
                    card_id,
                    operation,
                    run_id,
                    int(time.time()),
                    _json(before),
                    _json(intended),
                    _json(local_state),
                    before_hash,
                    intended_hash,
                    "prepared",
                ),
            )
        return write_id

    @staticmethod
    def _write(row):
        if row is None:
            return None
        result = dict(row)
        result["before"] = json.loads(result.pop("before_json"))
        result["intended"] = json.loads(result.pop("intended_json"))
        result["local_state"] = json.loads(result["local_state"])
        return result

    def get_write(self, write_id):
        return self._write(
            self.conn.execute(
                "SELECT * FROM card_writes WHERE id=?", (write_id,)
            ).fetchone()
        )

    def unresolved(self, connection_id=None, card_id=None):
        sql = "SELECT * FROM card_writes WHERE status='prepared'"
        args = []
        if connection_id is not None:
            sql += " AND connection_id=?"
            args.append(connection_id)
        if card_id is not None:
            sql += " AND card_id=?"
            args.append(card_id)
        return [
            self._write(r)
            for r in self.conn.execute(sql + " ORDER BY created_at,id", args)
        ]

    def mark_write(self, write_id, reconciliation):
        self.conn.execute(
            "UPDATE card_writes SET reconciliation=? WHERE id=? AND status='prepared'",
            (reconciliation, write_id),
        )

    def abandon_unconfirmed(self, write_id, review_id):
        """Retain the journal while allowing an explicitly reviewed retry."""
        with self.transaction():
            write = self.get_write(write_id)
            review = self.get_review(review_id)
            if (
                not write
                or not review
                or not review["consumed"]
                or write["status"] != "prepared"
                or write["reconciliation"] != "unconfirmed"
            ):
                return False
            scope = review["scope"]
            if (
                scope.get("retry_write_id") != write_id
                or scope.get("account_id") != write["connection_id"]
                or scope.get("card_id") != write["card_id"]
                or scope.get("remote_hash") != write["before_hash"]
            ):
                return False
            return (
                self.conn.execute(
                    "UPDATE card_writes SET status='superseded' WHERE id=? AND status='prepared' AND reconciliation='unconfirmed'",
                    (write_id,),
                ).rowcount
                == 1
            )

    def get_recovery_versions(self, connection_id, card_id):
        return [
            self._write(r)
            for r in self.conn.execute(
                "SELECT * FROM card_writes WHERE connection_id=? AND card_id=? AND status='confirmed' ORDER BY confirmed_at DESC,rowid DESC LIMIT 5",
                (connection_id, card_id),
            )
        ]

    def confirm_write(self, write_id):
        with self.transaction():
            write = self.get_write(write_id)
            if not write or write["status"] != "prepared":
                raise ValueError("Write is not unresolved")
            state = write["local_state"]
            cid, card = write["connection_id"], write["card_id"]
            tracks = state.get("tracks", [])
            now = int(time.time())
            self.conn.execute(
                "INSERT INTO confirmed_cards VALUES(?,?,?,?,?,?,?) ON CONFLICT(connection_id,card_id) DO UPDATE SET input_fingerprint=excluded.input_fingerprint, remote_fingerprint=excluded.remote_fingerprint, manifest_version=excluded.manifest_version, confirmed_at=excluded.confirmed_at, data=excluded.data",
                (
                    cid,
                    card,
                    state.get("input_fingerprint"),
                    state.get("remote_fingerprint", write["intended_hash"]),
                    state.get("manifest_version", 1),
                    now,
                    _json({k: v for k, v in state.items() if k != "tracks"}),
                ),
            )
            self.conn.execute(
                "DELETE FROM confirmed_tracks WHERE connection_id=? AND card_id=?",
                (cid, card),
            )
            for track in tracks:
                self.conn.execute(
                    "INSERT INTO confirmed_tracks VALUES(?,?,?,?,?)",
                    (cid, card, track["track_id"], track["position"], _json(track)),
                )
            self.conn.execute(
                "UPDATE card_writes SET status='confirmed',confirmed_at=? WHERE id=?",
                (now, write_id),
            )

    def record_account(self, run_id, connection_id, outcome, data):
        self.conn.execute(
            "INSERT OR REPLACE INTO run_accounts VALUES(?,?,?,?)",
            (run_id, connection_id, outcome, _json(data)),
        )

    def record_card(self, run_id, connection_id, card_id, outcome, data):
        self.conn.execute(
            "INSERT OR REPLACE INTO run_cards VALUES(?,?,?,?,?)",
            (run_id, connection_id, card_id, outcome, _json(data)),
        )

    def enqueue_or_get(self, request):
        with self.transaction():
            active = self.conn.execute(
                "SELECT * FROM runs WHERE status IN ('queued','running')"
            ).fetchone()
            target = _json(request.target)
            if active:
                same = (
                    active["trigger"],
                    active["mode"],
                    active["target"],
                    active["review_id"],
                ) == (request.trigger, request.mode, target, request.review_id)
                return active["id"], False, not same
            self.conn.execute(
                "INSERT INTO runs(id,trigger,mode,target,review_id,requested_at,status) VALUES(?,?,?,?,?,?,?)",
                (
                    request.id,
                    request.trigger,
                    request.mode,
                    target,
                    request.review_id,
                    request.requested_at,
                    "queued",
                ),
            )
            return request.id, True, False

    def queued_run(self):
        from .contracts import RunRequest

        row = self.conn.execute(
            "SELECT * FROM runs WHERE status='queued' ORDER BY requested_at,id LIMIT 1"
        ).fetchone()
        return (
            RunRequest(
                row["id"],
                row["trigger"],
                row["mode"],
                json.loads(row["target"]),
                row["requested_at"],
                row["review_id"],
            )
            if row
            else None
        )

    def claim(self, run_id, now):
        with self.transaction():
            return (
                self.conn.execute(
                    "UPDATE runs SET status='running',started_at=? WHERE id=? AND status='queued'",
                    (now, run_id),
                ).rowcount
                == 1
            )

    def finish(self, run_id, result, now=None):
        if result.status not in {"success", "partial", "failed", "interrupted"}:
            raise ValueError("Invalid terminal status")
        with self.transaction():
            changed = self.conn.execute(
                "UPDATE runs SET status=?,reason=?,counts=?,finished_at=? WHERE id=? AND status='running'",
                (
                    result.status,
                    result.reason,
                    _json(result.counts),
                    now or int(time.time()),
                    run_id,
                ),
            ).rowcount
            if changed and result.status == "success":
                self.conn.execute(
                    "INSERT INTO metadata(key,value) SELECT 'last_successful_sync',? FROM runs WHERE id=? AND mode='sync' ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(now or int(time.time())), run_id),
                )
            return bool(changed)

    def recover_running(self, now):
        self.conn.execute(
            "UPDATE runs SET status='interrupted',reason='interrupted',finished_at=? WHERE status='running'",
            (now,),
        )

    def read_schedule(self):
        return dict(self.conn.execute("SELECT * FROM schedule WHERE id=1").fetchone())

    def update_schedule(self, enabled, interval_hours, revision, now):
        if (
            isinstance(interval_hours, bool)
            or not isinstance(interval_hours, int)
            or not 1 <= interval_hours <= 720
        ):
            raise ValueError("Interval must be 1–720 hours")
        with self.transaction():
            return (
                self.conn.execute(
                    "UPDATE schedule SET enabled=?,interval_hours=?,next_due=?,revision=revision+1,updated_at=? WHERE id=1 AND revision=?",
                    (
                        int(enabled),
                        interval_hours,
                        now + interval_hours * 3600 if enabled else None,
                        now,
                        revision,
                    ),
                ).rowcount
                == 1
            )

    def advance_schedule(self, now, revision=None):
        with self.transaction():
            row = self.read_schedule()
            if (
                not row["enabled"]
                or row["next_due"] is None
                or row["next_due"] > now
                or (revision is not None and revision != row["revision"])
            ):
                return False
            interval = row["interval_hours"] * 3600
            due = row["next_due"] + ((now - row["next_due"]) // interval + 1) * interval
            self.conn.execute(
                "UPDATE schedule SET next_due=? WHERE id=1 AND revision=?",
                (due, row["revision"]),
            )
            return True

    def claim_next(self, now):
        """Claim queued work or one due slot and advance its cadence atomically."""
        from .contracts import RunRequest

        with self.transaction():
            row = self.conn.execute(
                "SELECT * FROM runs WHERE status='queued' ORDER BY requested_at,id LIMIT 1"
            ).fetchone()
            schedule = self.read_schedule()
            if row is None:
                if self.conn.execute(
                    "SELECT 1 FROM runs WHERE status='running'"
                ).fetchone():
                    return None, None
                if (
                    not schedule["enabled"]
                    or schedule["next_due"] is None
                    or schedule["next_due"] > now
                ):
                    return None, None
                request = RunRequest(str(uuid.uuid4()), "scheduled", "sync", None, now)
                self.conn.execute(
                    "INSERT INTO runs(id,trigger,mode,target,requested_at,status,started_at,schedule_revision) VALUES(?,?,?,?,?,'running',?,?)",
                    (
                        request.id,
                        request.trigger,
                        request.mode,
                        _json(None),
                        now,
                        now,
                        schedule["revision"],
                    ),
                )
            else:
                request = RunRequest(
                    row["id"],
                    row["trigger"],
                    row["mode"],
                    json.loads(row["target"]),
                    row["requested_at"],
                    row["review_id"],
                )
                self.conn.execute(
                    "UPDATE runs SET status='running',started_at=?,schedule_revision=? WHERE id=? AND status='queued'",
                    (now, schedule["revision"], request.id),
                )
            consumes = request.mode == "sync" and not request.target
            if (
                consumes
                and schedule["enabled"]
                and schedule["next_due"] is not None
                and schedule["next_due"] <= now
            ):
                interval = schedule["interval_hours"] * 3600
                due = (
                    schedule["next_due"]
                    + ((now - schedule["next_due"]) // interval + 1) * interval
                )
                self.conn.execute("UPDATE schedule SET next_due=? WHERE id=1", (due,))
            return request, schedule["revision"] if consumes else None

    def create_review(self, scope, expires_at):
        review_id = str(uuid.uuid4())
        self.conn.execute(
            "INSERT INTO reviews(id,scope,expires_at) VALUES(?,?,?)",
            (review_id, _json(scope), expires_at),
        )
        return review_id

    def get_review(self, review_id):
        row = self.conn.execute(
            "SELECT * FROM reviews WHERE id=?", (review_id,)
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["scope"] = json.loads(result["scope"])
        return result

    def consume_review(self, review_id, now):
        with self.transaction():
            review = self.get_review(review_id)
            if not review or review["consumed"] or review["expires_at"] <= now:
                return None
            self.conn.execute("UPDATE reviews SET consumed=1 WHERE id=?", (review_id,))
            return review

    def enqueue_reviewed(self, request, now):
        with self.transaction():
            active = self.conn.execute(
                "SELECT * FROM runs WHERE status IN ('queued','running')"
            ).fetchone()
            if active:
                same = (
                    active["trigger"],
                    active["mode"],
                    active["target"],
                    active["review_id"],
                ) == (
                    request.trigger,
                    request.mode,
                    _json(request.target),
                    request.review_id,
                )
                return active["id"], False, not same
            review = self.get_review(request.review_id)
            if not review or review["consumed"] or review["expires_at"] <= now:
                raise ValueError("Review is unavailable")
            scope = review["scope"]
            target = request.target or {}
            context = self.review_context(scope.get("account_id"))
            if (
                request.mode != scope.get("operation")
                or target.get("account_id") != scope.get("account_id")
                or target.get("card_id") != scope.get("card_id")
                or target.get("backup_id") != scope.get("backup_id")
                or context is None
                or any(scope.get(key) != value for key, value in context.items())
            ):
                raise ValueError("Review no longer matches request")
            self.conn.execute(
                "UPDATE reviews SET consumed=1 WHERE id=?", (request.review_id,)
            )
            self.conn.execute(
                "INSERT INTO runs(id,trigger,mode,target,review_id,requested_at,status) VALUES(?,?,?,?,?,?,?)",
                (
                    request.id,
                    request.trigger,
                    request.mode,
                    _json(request.target),
                    request.review_id,
                    request.requested_at,
                    "queued",
                ),
            )
            return request.id, True, False

    def review_context(self, account_id):
        admin = self.conn.execute(
            "SELECT session_generation FROM admin WHERE id=1"
        ).fetchone()
        account = self.conn.execute(
            "SELECT generation FROM connections WHERE id=? AND provider='yoto' AND status='connected'",
            (account_id,),
        ).fetchone()
        spotify = self.conn.execute(
            "SELECT generation,id FROM connections WHERE provider='spotify' AND status='connected'"
        ).fetchone()
        if not admin or not account or not spotify:
            return None
        return {
            "admin_generation": admin[0],
            "connection_generation": account[0],
            "spotify_generation": spotify[0],
            "spotify_id": spotify[1],
        }

    def prune(self, now, batch=100):
        """Prune terminal history in small batches; journals survive run deletion."""
        with self.transaction():
            self.conn.execute(
                "DELETE FROM runs WHERE id IN (SELECT id FROM runs WHERE status NOT IN ('queued','running') AND (finished_at < ? OR id NOT IN (SELECT id FROM runs WHERE status NOT IN ('queued','running') ORDER BY finished_at DESC,id DESC LIMIT 500)) LIMIT ?)",
                (now - 30 * 86400, batch),
            )
            self.conn.execute("DELETE FROM oauth_attempts WHERE expires_at < ?", (now,))
            self.conn.execute(
                "DELETE FROM reviews WHERE expires_at < ?", (now - 30 * 86400,)
            )
            self.conn.execute(
                "DELETE FROM card_writes WHERE id IN (SELECT w.id FROM card_writes w WHERE w.status='confirmed' AND (w.confirmed_at < ? OR (SELECT COUNT(*) FROM card_writes newer WHERE newer.status='confirmed' AND newer.connection_id=w.connection_id AND newer.card_id=w.card_id AND (newer.confirmed_at > w.confirmed_at OR (newer.confirmed_at=w.confirmed_at AND newer.rowid > w.rowid))) >= 5) LIMIT ?)",
                (now - 30 * 86400, batch),
            )

    def heartbeat(self, instance_id, started_at, now, active_run_id=None):
        self.conn.execute(
            "UPDATE worker_status SET instance_id=?,started_at=?,heartbeat=?,active_run_id=? WHERE id=1",
            (instance_id, started_at, now, active_run_id),
        )
