"""Format stored UTC timestamps and structured, operator-safe data."""

import json
from collections import Counter
from datetime import UTC, datetime
from difflib import SequenceMatcher
from itertools import zip_longest

from ..exceptions import DOWNLOAD_DETAILS
from ..reporting import legacy_track_failures

_PROVIDERS = {"spotify": "Spotify", "yoto": "Yoto"}
_STEPS = {
    "authorize_connection": "Authorize connection",
    "discover_cards": "Discover MYO cards",
    "read_playlist": "Read playlist",
    "read_card_content": "Read card content",
    "reconcile_card": "Check for an unconfirmed card update",
    "stage_artwork": "Prepare card artwork",
    "stage_audio": "Prepare card audio",
    "upload_audio": "Upload audio file",
    "transcode_audio": "Check transcoded audio",
    "recheck_card_content": "Recheck card content before publishing",
    "recheck_playlist": "Recheck playlist before publishing",
    "restore_card": "Restore card",
}
_EVENTS = {
    "run_started": "Run started",
    "connection_failed": "Connection check failed",
    "account_started": "Discovering Yoto MYO cards",
    "account_discovered": "Yoto MYO cards discovered",
    "card_planning": "Planning card changes",
    "card_planned": "Card changes planned",
    "card_staging": "Preparing audio tracks",
    "track_skipped": "Track skipped",
    "card_publishing": "Publishing card to Yoto",
    "card_finished": "Card finished",
    "account_finished": "Yoto card results",
    "run_finished": "Run finished",
}
_CHANGE_OUTCOMES = {
    "updated": "succeeded",
    "partial": "succeeded",
    "blocked": "failed",
    "failed": "failed",
    "uncertain": "unconfirmed",
}


def _label(code):
    if code == "partial":
        return "Partial success"
    return code.replace("_", " ").capitalize()


def failure_label(info):
    parts = [
        _PROVIDERS.get(info.get("provider")),
        _STEPS.get(info.get("step")),
    ]
    code = info.get("error_code") or info.get("reason")
    if code:
        reason = "Authorization required" if code == "auth_required" else _label(code)
        status = info.get("http_status")
        if type(status) is int and 100 <= status <= 599:
            reason += f" (HTTP {status})"
        parts.append(reason)
    return " · ".join(part for part in parts if part)


def _format_duration(seconds):
    minutes, seconds = divmod(round(seconds), 60)
    if minutes:
        return f"{minutes}:{seconds:02d} min"
    return f"{seconds} s"


def download_summary(info):
    parts = []
    if title := info.get("track_title"):
        parts.append(f"Failed track “{title}”")
    tool = info.get("tool")
    if tool:
        if (exit_code := info.get("exit_code")) is not None:
            tool += f" exited with code {exit_code}"
        parts.append(tool)
    if status := info.get("http_status"):
        parts.append(f"HTTP {status}")
    if detail := DOWNLOAD_DETAILS.get(info.get("detail")):
        parts.append(detail)
    if check := info.get("duration_check"):
        expected = check["spotify_seconds"]
        downloaded = check["downloaded_seconds"]
        difference = abs(downloaded - expected)
        tolerance = check["tolerance_seconds"]
        parts.append(
            f"Spotify {_format_duration(expected)} · Downloaded {_format_duration(downloaded)} · "
            f"Difference {_format_duration(difference)} · Allowed {_format_duration(tolerance)}"
        )
    return " · ".join(parts)


def track_failure_reason(info):
    download = info.get("download", {})
    if check := download.get("duration_check"):
        spotify = _format_duration(check["spotify_seconds"])
        youtube = _format_duration(check["downloaded_seconds"])
        return f"Different duration · Spotify {spotify} · YouTube {youtube}"
    if detail := DOWNLOAD_DETAILS.get(download.get("detail")):
        return detail
    code = info.get("error_code")
    if code == "upload_failed":
        return (
            "Artwork upload failed"
            if info.get("step") == "stage_artwork"
            else "Audio upload failed"
        )
    if code == "transcode_failed":
        return "Audio transcoding failed"
    return failure_label(info)


def duration_mismatch(info):
    download = info.get("download", {})
    check = download.get("duration_check")
    if download.get("detail") == "duration_mismatch" and check:
        seconds = check["downloaded_seconds"]
        if 0.001 <= seconds < 2**53 / 1000:
            return {
                "duration_ms": round(seconds * 1000),
                "video_id": download.get("youtube_video_id"),
            }
    return None


def _quantity(count, singular):
    return f"{count} {singular}" + ("" if count == 1 else "s")


def comparison_track_ids(comparison):
    return {
        track_id
        for key in ("before_track_ids", "after_track_ids")
        for track_id in (comparison or {}).get(key, [])
        if track_id
    }


def card_diff_id(connection, card, run_id=None):
    return "-".join(part for part in ("diff", run_id, connection, card) if part)


def track_comparison(changes, outcome=None, skipped=()):
    if (
        not isinstance(changes, dict)
        or not {
            "before_titles",
            "after_titles",
        }
        <= changes.keys()
    ):
        return None

    def track_list(key):
        stored = changes[key]
        # Log events store a bounded prefix and the full count.
        if isinstance(stored, dict):
            return stored["titles"], stored["count"]
        return stored, len(stored)

    before, before_count = track_list("before_titles")
    after, after_count = track_list("after_titles")
    # Older partial runs only stored the published subset.
    status = _CHANGE_OUTCOMES.get(outcome)
    if outcome == "partial" and "failed_positions" not in changes:
        status = None
    failed_positions = set(changes.get("failed_positions", []))
    after_outcomes = (
        {
            index + 1: "failed" if index in failed_positions else status
            for index in range(len(after))
        }
        if status
        else {}
    )
    failures = changes.get("track_failures")
    if failures is None and status and failed_positions and skipped:
        failures = legacy_track_failures(
            failed_positions.intersection(range(len(after))), after, skipped
        )
    after_failure_reasons = {
        index + 1: track_failure_reason(failure)
        for index in failed_positions
        if status and (failure := (failures or {}).get(str(index)))
    }
    duration_mismatches = {
        index: mismatch
        for index in after_failure_reasons
        if (mismatch := duration_mismatch(failures[str(index - 1)]))
    }
    removed = (
        Counter(track_list("removed")[0])
        if status and "removed" in changes
        else Counter()
    )
    before_outcomes = {}
    rows = []
    matcher = SequenceMatcher(None, before, after, autojunk=False)
    for tag, left_start, left_end, right_start, right_end in matcher.get_opcodes():
        left = [(index + 1, before[index]) for index in range(left_start, left_end)]
        right = [(index + 1, after[index]) for index in range(right_start, right_end)]
        if tag != "equal" and removed:
            for position, title in left:
                if removed[title]:
                    before_outcomes[position] = status
                    removed[title] -= 1
        rows.extend((tag != "equal", old, new) for old, new in zip_longest(left, right))

    before_title, after_title = changes.get("before_title"), changes.get("after_title")
    truncated = len(before) < before_count or len(after) < after_count
    title_change = (before_title, after_title) if before_title != after_title else None
    return {
        "rows": rows,
        "title_change": title_change,
        "title_outcome": status,
        "before_outcomes": before_outcomes,
        "after_outcomes": after_outcomes,
        "after_failure_reasons": after_failure_reasons,
        "duration_mismatches": duration_mismatches,
        "before_track_ids": changes.get("before_track_ids", [])[: len(before)],
        "after_track_ids": changes.get("after_track_ids", [])[: len(after)],
        "after_label": "Proposed" if status and outcome != "updated" else "After",
        "before_count": before_count,
        "after_count": after_count,
        "truncated": truncated,
        "visible_limit": max(len(before), len(after)),
        "unchanged": (
            not truncated
            and not title_change
            and before == after
            and status in (None, "succeeded")
            and not failed_positions
        ),
    }


def present_event(row, skips_by_card):
    event = dict(row)
    dt = datetime.fromtimestamp(event["timestamp"], UTC)
    fields = json.loads(event["fields"])
    code = event["code"]
    parts = [_EVENTS.get(code, _label(code))]
    notes = []
    if card := fields.get("card_id"):
        parts.append(f"Card {card}")
    if outcome := fields.get("outcome"):
        parts.append(_label(outcome))
    if (
        code != "account_finished" or fields.get("step") or not fields.get("count")
    ) and (detail := failure_label(fields)):
        parts.append(detail)
    if code == "run_started" and (total := fields.get("total")) is not None:
        parts.append(_quantity(total, "Yoto account"))
    if code == "account_discovered":
        parts.append(_quantity(fields["total"], "MYO card") + " found")
        if (matched := fields.get("matched")) is not None:
            parts.append(
                _quantity(matched, "card") + " with Spotify playlist references"
            )
        parts.append(f"{fields['count']} selected for this run")
    card_key = (fields.get("account_id"), fields.get("card_id"))
    comparison = track_comparison(
        fields.get("plan"),
        fields.get("outcome") if code == "card_finished" else None,
        skips_by_card.get(card_key, ()),
    )
    if comparison and code == "card_planned":
        before_count, after_count = (
            comparison["before_count"],
            comparison["after_count"],
        )
        parts.append(f"{before_count} → {_quantity(after_count, 'track')}")
    if code == "card_staging" and (total := fields.get("total")) is not None:
        parts.append(_quantity(total, "track") + " in the proposed card")
        if (reuse := fields.get("reuse")) is not None:
            notes.insert(
                0,
                f"Audio preparation · {reuse} already staged on Yoto · {total - reuse} to prepare and upload",
            )
    if download := fields.get("download"):
        notes.append(download_summary(download))
    elif title := fields.get("track_title"):
        notes.append(f"Failed track “{title}”")
    if code == "account_finished" and (count := fields.get("count")) is not None:
        parts.append(_quantity(count, "card") + " processed")
        if (succeeded := fields.get("succeeded")) is not None and count:
            parts.append(f"{succeeded} succeeded")
            unchanged = fields.get("unchanged", 0)
            if unchanged:
                parts.append(f"{unchanged} unchanged")
            if attention := count - succeeded - unchanged:
                parts.append(
                    f"{attention} need" + ("s" if attention == 1 else "") + " attention"
                )
    return {
        **event,
        "date": dt.strftime("%d %b %Y"),
        "time": dt.strftime("%H:%M:%S UTC"),
        "datetime": dt.isoformat(timespec="seconds"),
        "message": " · ".join(parts),
        "notes": notes,
        "track_comparison": comparison,
        "card_key": card_key,
        "diff_id": f"diff-{event['run_id']}-event-{event['sequence']}",
    }


def install(app):
    app.add_template_global(card_diff_id)
    app.add_template_filter(failure_label)
    app.add_template_filter(download_summary)

    @app.template_filter("stamp")
    def stamp(value):
        if not value:
            return "—"
        return datetime.fromtimestamp(value, UTC).strftime("%d %b %Y, %H:%M UTC")

    @app.template_filter("json_decode")
    def json_decode(value):
        return json.loads(value) if isinstance(value, str) else value
