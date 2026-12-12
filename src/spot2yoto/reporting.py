"""Bounded, allowlisted run events shared by the UI and application log."""

from __future__ import annotations

import json
import logging
import re
import time

_ALLOWED = {
    "stage",
    "outcome",
    "count",
    "total",
    "added",
    "removed",
    "moved",
    "error_code",
    "retry_at",
    "duration_seconds",
    "reason",
}
_VALUES = {
    "auth_required",
    "permission_denied",
    "source_incomplete",
    "unsupported_item",
    "rate_limited",
    "download_failed",
    "match_uncertain",
    "upload_failed",
    "transcode_timeout",
    "manifest_invalid",
    "remote_changed",
    "write_uncertain",
    "storage_full",
    "worker_offline",
    "interrupted",
    "internal_error",
    "review_required",
    "no_matches",
    "discovery",
    "planning",
    "staging",
    "publishing",
    "confirmation",
    "recovery",
    "success",
    "partial",
    "failed",
    "blocked",
    "updated",
    "unchanged",
    "previewed",
    "uncertain",
    "restored",
}
_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_LOG = logging.getLogger("spot2yoto.events")


class Reporter:
    def __init__(self, db, run_id):
        self.db = db
        self.run_id = run_id

    def emit(self, code, level, account_id=None, card_id=None, **safe_fields):
        if not _CODE.fullmatch(code) or level not in {
            "debug",
            "info",
            "warning",
            "error",
        }:
            raise ValueError("Invalid event")
        fields = {}
        for key, value in safe_fields.items():
            if key not in _ALLOWED:
                continue
            if (
                isinstance(value, int)
                or value is None
                or (isinstance(value, str) and value in _VALUES)
            ):
                fields[key] = value
        for key, value in (("account_id", account_id), ("card_id", card_id)):
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
                fields[key] = value
        encoded = json.dumps(fields, separators=(",", ":"), sort_keys=True)
        with self.db.transaction():
            row = self.db.conn.execute(
                "SELECT COALESCE(MAX(sequence),0),COUNT(*) FROM run_events WHERE run_id=?",
                (self.run_id,),
            ).fetchone()
            sequence, count = row
            if count >= 1000:
                return
            if count == 999:
                code, level, encoded = "events_truncated", "warning", "{}"
            timestamp = int(time.time())
            self.db.conn.execute(
                "INSERT INTO run_events VALUES(?,?,?,?,?,?)",
                (self.run_id, sequence + 1, timestamp, level, code, encoded),
            )
            self.db.conn.execute(
                "UPDATE worker_status SET last_progress=? WHERE id=1 AND active_run_id=?",
                (timestamp, self.run_id),
            )
        _LOG.log(getattr(logging, level.upper()), "%s %s", code, encoded)
