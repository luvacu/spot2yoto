"""Bounded, allowlisted run events shared by the UI and application log."""

from __future__ import annotations

import json
import logging
import math
import re
import time

from .exceptions import DOWNLOAD_DETAILS
from .youtube import VIDEO_ID

_ALLOWED = {
    "stage",
    "outcome",
    "count",
    "total",
    "added",
    "removed",
    "moved",
    "matched",
    "succeeded",
    "unchanged",
    "reuse",
    "error_code",
    "retry_at",
    "duration_seconds",
    "reason",
}
_PROVIDERS = {"spotify", "yoto"}
_STEPS = {
    "authorize_connection",
    "discover_cards",
    "read_playlist",
    "read_card_content",
    "reconcile_card",
    "stage_artwork",
    "stage_audio",
    "upload_audio",
    "transcode_audio",
    "recheck_card_content",
    "recheck_playlist",
    "restore_card",
}
_VALUES = {
    "auth_required",
    "multiple_connections",
    "permission_denied",
    "source_incomplete",
    "unsupported_item",
    "rate_limited",
    "download_failed",
    "match_uncertain",
    "upload_failed",
    "transcode_failed",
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
_SPOTIFY_TRACK_ID = re.compile(r"[A-Za-z0-9]{1,64}\Z")
_LOG = logging.getLogger("spot2yoto.events")
_TRACK_LIST_LIMIT = 100
_LINK = re.compile(r"(?:https?://|yoto:#)\S+", re.IGNORECASE)


def _display_text(value):
    if not isinstance(value, str):
        return ""
    value = _LINK.sub("[link]", value)
    return " ".join(
        "".join(c for c in value if c.isprintable() or c.isspace()).split()
    )[:256]


def download_fields(data):
    fields = {}
    if title := _display_text(data.get("track_title")):
        fields["track_title"] = title
    if isinstance(detail := data.get("detail"), str) and detail in DOWNLOAD_DETAILS:
        fields["detail"] = detail
    if data.get("tool") in ("yt-dlp", "ffmpeg", "ffprobe"):
        fields["tool"] = data["tool"]
    if type(data.get("exit_code")) is int and -255 <= data["exit_code"] <= 255:
        fields["exit_code"] = data["exit_code"]
    if type(data.get("http_status")) is int and 400 <= data["http_status"] <= 599:
        fields["http_status"] = data["http_status"]
    if data.get("detail") == "duration_mismatch" and isinstance(
        check := data.get("duration_check"), dict
    ):
        durations = {
            key: check.get(key)
            for key in ("spotify_seconds", "downloaded_seconds", "tolerance_seconds")
        }
        if all(
            type(value) in (int, float) and value > 0 and math.isfinite(value)
            for value in durations.values()
        ):
            fields["duration_check"] = durations
            if isinstance(
                video_id := data.get("youtube_video_id"), str
            ) and VIDEO_ID.fullmatch(video_id):
                fields["youtube_video_id"] = video_id
    return fields


def track_failure_fields(info):
    if isinstance(download := info.get("download"), dict):
        download = download_fields(download)
        if "detail" in download:
            return {
                "download": {
                    key: download[key]
                    for key in ("detail", "duration_check", "youtube_video_id")
                    if key in download
                }
            }
    fields = {
        key: value
        for key, allowed in (
            ("error_code", _VALUES),
            ("provider", _PROVIDERS),
            ("step", _STEPS),
        )
        if isinstance(value := info.get(key), str) and value in allowed
    }
    status = info.get("http_status")
    if type(status) is int and 400 <= status <= 599:
        fields["http_status"] = status
    return fields


def legacy_track_failures(positions, titles, skipped):
    failures = {}
    # Older workers logged skips in proposed track order without a position.
    for index, skip in zip(sorted(positions), skipped):
        title = skip.get("track_title") or (skip.get("download") or {}).get(
            "track_title"
        )
        if title != _display_text(titles[index]):
            break
        failures[str(index)] = track_failure_fields(skip)
    return failures


def _plan_fields(plan):
    fields = {
        key: _display_text(plan.get(key)) for key in ("before_title", "after_title")
    }
    for key in ("before_titles", "after_titles", "added", "removed"):
        if not isinstance(titles := plan.get(key), list):
            return {}
        fields[key] = {
            "count": len(titles),
            "titles": [_display_text(title) for title in titles[:_TRACK_LIST_LIMIT]],
        }
    for key in ("before_track_ids", "after_track_ids"):
        if isinstance(track_ids := plan.get(key), list):
            fields[key] = [
                track_id
                if isinstance(track_id, str) and _SPOTIFY_TRACK_ID.fullmatch(track_id)
                else None
                for track_id in track_ids[:_TRACK_LIST_LIMIT]
            ]
    fields["order_changed"] = plan.get("order_changed") is True
    if isinstance(positions := plan.get("failed_positions"), list):
        visible = len(fields["after_titles"]["titles"])
        fields["failed_positions"] = sorted(
            {
                index
                for index in positions
                if type(index) is int and 0 <= index < visible
            }
        )
        if isinstance(failures := plan.get("track_failures"), dict):
            fields["track_failures"] = {
                str(index): track_failure_fields(failure)
                for index in fields["failed_positions"]
                if isinstance(failure := failures.get(str(index)), dict)
            }
    return fields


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
            if key == "plan" and isinstance(value, dict):
                fields[key] = _plan_fields(value)
            elif key == "download" and isinstance(value, dict):
                fields[key] = download_fields(value)
            elif key == "track_title":
                if title := _display_text(value):
                    fields[key] = title
            elif key == "provider":
                if isinstance(value, str) and value in _PROVIDERS:
                    fields[key] = value
            elif key == "step":
                if isinstance(value, str) and value in _STEPS:
                    fields[key] = value
            elif key == "http_status":
                if type(value) is int and 100 <= value <= 599:
                    fields[key] = value
            elif key in _ALLOWED and (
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
                code, level, fields, encoded = "events_truncated", "warning", {}, "{}"
            timestamp = int(time.time())
            self.db.conn.execute(
                "INSERT INTO run_events VALUES(?,?,?,?,?,?)",
                (self.run_id, sequence + 1, timestamp, level, code, encoded),
            )
            self.db.conn.execute(
                "UPDATE worker_status SET last_progress=? WHERE id=1 AND active_run_id=?",
                (timestamp, self.run_id),
            )
        # Private card and track names are for the authenticated run page.
        if plan := fields.get("plan"):
            fields["plan"] = {
                key: value["count"]
                for key, value in plan.items()
                if isinstance(value, dict) and "count" in value
            }
        if download := fields.get("download"):
            download.pop("track_title", None)
            download.pop("youtube_video_id", None)
        fields.pop("track_title", None)
        _LOG.log(
            getattr(logging, level.upper()),
            "%s %s",
            code,
            json.dumps(fields, separators=(",", ":"), sort_keys=True),
        )
