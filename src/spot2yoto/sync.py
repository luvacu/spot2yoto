"""Card planning and journal-first publication."""

from __future__ import annotations

import math
import re
import sqlite3
import time
from collections import Counter
from dataclasses import dataclass
from functools import partial
from urllib.parse import urlsplit

from spot2yoto.contracts import CardResult
from spot2yoto.download import (
    audio_recipe,
    clean_abandoned,
    download_track,
    duration_matches,
)
from spot2yoto.exceptions import (
    AuthError,
    DownloadError,
    SpotifyError,
    TranscodeError,
    UploadError,
    YotoAPIError,
    provider_error_code,
)
from spot2yoto.manifest import (
    MANIFEST_VERSION,
    matches_published_content,
    remote_fingerprint,
    source_fingerprint,
    stable_url,
    writable_content,
)
from spot2yoto.models import YotoChapter, YotoContentPayload
from spot2yoto.recovery import reconcile_card
from spot2yoto.reporting import download_fields, track_failure_fields
from spot2yoto.spotify import fetch_playlist
from spot2yoto.yoto_client import _build_content_body, file_sha256, is_transcoded_sha256

_URL = re.compile(r'https?://[^\s<>"\']+', re.IGNORECASE)
_ID = re.compile(r"[A-Za-z0-9]{1,64}\Z")


@dataclass
class Mapping:
    card: object
    spotify_urls: list[str]
    malformed: bool = False


def parse_links(description: str) -> tuple[list[str], bool]:
    links, invalid = [], False
    for match in _URL.finditer(description):
        raw = match.group().rstrip(".,;:!?)]}")
        try:
            u = urlsplit(raw)
            port = u.port
            parts = u.path.strip("/").split("/")
            recognizable = (
                (u.hostname or "").lower() == "open.spotify.com"
                and parts
                and parts[0] == "playlist"
            )
            if not recognizable:
                continue
            if (
                u.scheme != "https"
                or u.hostname != "open.spotify.com"
                or u.username
                or u.password
                or port not in (None, 443)
                or len(parts) != 2
                or not _ID.fullmatch(parts[1])
            ):
                invalid = True
                continue
            url = f"https://open.spotify.com/playlist/{parts[1]}"
            if url not in links:
                links.append(url)
        except ValueError:
            invalid = True
    return links, invalid


def discover_mappings(yoto, sp=None, verbose=False):
    mappings = []
    for card in yoto.list_myo_cards():
        urls, malformed = parse_links(card.description)
        if urls or malformed:
            mappings.append(Mapping(card, urls, malformed))
    return mappings


def _merge(playlists):
    seen, tracks = set(), []
    for playlist in playlists:
        for track in playlist.tracks:
            if track.track_id not in seen:
                seen.add(track.track_id)
                tracks.append(track.model_copy(update={"position": len(tracks)}))
    return tracks


def _chapter_title(name, artist):
    return f"{name} - {artist.split(',')[0].strip()}"


def _card_tracks(chapters):
    entries = []
    for chapter in chapters:
        if not isinstance(chapter, dict):
            continue
        chapter_title = chapter.get("title") or "Untitled track"
        tracks = chapter.get("tracks", [chapter])
        if isinstance(tracks, list):
            for track in tracks:
                if isinstance(track, dict):
                    title = track.get("title") or chapter_title
                    url = track.get("trackUrl")
                    entries.append(
                        (
                            title if isinstance(title, str) else "Untitled track",
                            url if isinstance(url, str) else None,
                        )
                    )
    return entries


def _card_diff(before, after_title, after_tracks, confirmed_tracks):
    known_tracks = {}
    for track in confirmed_tracks:
        if (
            track.get("title")
            and track.get("artist")
            and track.get("transcoded_sha256")
        ):
            key = (
                _chapter_title(track["title"], track["artist"]),
                f"yoto:#{track['transcoded_sha256']}",
            )
            # Two Spotify tracks can have the same title and use the same audio.
            known_tracks[key] = None if key in known_tracks else track["track_id"]
    before_tracks = _card_tracks(before["content"]["chapters"])
    before_titles = [title for title, _ in before_tracks]
    after_titles = [title for title, _ in after_tracks]
    common = Counter(before_titles) & Counter(after_titles)

    def partition(titles):
        shared, different = [], []
        remaining = common.copy()
        for title in titles:
            if remaining[title]:
                shared.append(title)
                remaining[title] -= 1
            else:
                different.append(title)
        return shared, different

    current, removed = partition(before_titles)
    proposed, added = partition(after_titles)
    return {
        "before_title": before.get("title", ""),
        "after_title": after_title,
        "before_titles": before_titles,
        "after_titles": after_titles,
        "before_track_ids": [known_tracks.get(track) for track in before_tracks],
        "after_track_ids": [track_id for _, track_id in after_tracks],
        "added": added,
        "removed": removed,
        "order_changed": current != proposed,
    }


def _restore(db, request, account_id, card, yoto, stop_requested, reporter=None):
    target = request.target or {}
    backup = db.get_write(target["backup_id"])
    if (
        not backup
        or backup["status"] != "confirmed"
        or backup["connection_id"] != account_id
        or backup["card_id"] != card.card_id
    ):
        return CardResult(
            account_id,
            card.card_id,
            card.title,
            "blocked",
            error_code="restore_unavailable",
        )
    before = writable_content(yoto.get_content(card.card_id))
    if not isinstance(
        before.get("content", {}).get("chapters"), list
    ) or not isinstance(before.get("metadata"), dict):
        return CardResult(
            account_id,
            card.card_id,
            card.title,
            "blocked",
            error_code="manifest_invalid",
        )
    intended = backup["intended"]
    state = backup["local_state"]
    tracks = state.get("tracks", [])
    chapters = intended.get("content", {}).get("chapters", [])
    if (
        not tracks
        or len(tracks) != len(chapters)
        or remote_fingerprint(intended) != backup["intended_hash"]
    ):
        return CardResult(
            account_id,
            card.card_id,
            card.title,
            "blocked",
            error_code="restore_unavailable",
        )
    for track, chapter in zip(tracks, chapters):
        chapter_tracks = chapter.get("tracks", []) if isinstance(chapter, dict) else []
        expected_url = "yoto:#" + str(track.get("transcoded_sha256", ""))
        if (
            len(chapter_tracks) != 1
            or chapter_tracks[0].get("trackUrl") != expected_url
        ):
            return CardResult(
                account_id,
                card.card_id,
                card.title,
                "blocked",
                error_code="restore_unavailable",
            )
        if not track.get("upload_id") or not track.get("transcoded_sha256"):
            return CardResult(
                account_id,
                card.card_id,
                card.title,
                "blocked",
                error_code="restore_unavailable",
            )
        try:
            media = yoto.poll_transcode(track["upload_id"], interval=0, max_attempts=1)
            if (
                media.transcoded_sha256 != track["transcoded_sha256"]
                or media.duration != track.get("duration")
                or media.file_size != track.get("file_size")
                or media.channels != track.get("channels")
                or media.format != track.get("format")
            ):
                raise ValueError
        except AuthError:
            raise
        except Exception:  # noqa: BLE001 - fail closed across provider boundaries
            return CardResult(
                account_id,
                card.card_id,
                card.title,
                "blocked",
                error_code="restore_unavailable",
            )
    before_hash = remote_fingerprint(before)
    context = db.review_context(account_id)
    if not context:
        return CardResult(
            account_id, card.card_id, card.title, "blocked", error_code="auth_required"
        )
    scope = {
        **context,
        "account_id": account_id,
        "card_id": card.card_id,
        "operation": "restore",
        "backup_id": target["backup_id"],
        "remote_hash": before_hash,
        "intended_hash": backup["intended_hash"],
    }
    diff = _card_diff(
        before,
        intended.get("title", ""),
        [
            (title, track["track_id"])
            for (title, _), track in zip(_card_tracks(chapters), tracks, strict=True)
        ],
        db.get_confirmed_tracks(account_id, card.card_id),
    )
    if reporter:
        reporter.emit("card_planned", "info", account_id, card.card_id, plan=diff)
    if request.mode == "preview":
        diff["review_id"] = db.create_review(scope, int(time.time()) + 900)
        return CardResult(account_id, card.card_id, card.title, "previewed", diff=diff)
    review = db.get_review(request.review_id) if request.review_id else None
    if (
        not review
        or not review["consumed"]
        or review["expires_at"] <= int(time.time())
        or review["scope"] != scope
    ):
        return CardResult(
            account_id,
            card.card_id,
            card.title,
            "blocked",
            error_code="review_required",
            diff=diff,
        )
    if (
        stop_requested()
        or remote_fingerprint(yoto.get_content(card.card_id)) != before_hash
    ):
        return CardResult(
            account_id,
            card.card_id,
            card.title,
            "blocked",
            error_code="remote_changed",
            diff=diff,
        )
    if (
        review["expires_at"] <= int(time.time())
        or db.review_context(account_id) != context
    ):
        return CardResult(
            account_id,
            card.card_id,
            card.title,
            "blocked",
            error_code="review_required",
            diff=diff,
        )
    local = {
        **state,
        "input_fingerprint": None,
        "remote_fingerprint": backup["intended_hash"],
    }
    write = db.prepare_write(
        account_id,
        card.card_id,
        request.id,
        "restore",
        before,
        intended,
        local,
        before_hash,
        backup["intended_hash"],
    )
    if stop_requested():
        db.mark_write(write, "unconfirmed")
        return CardResult(
            account_id,
            card.card_id,
            card.title,
            "blocked",
            error_code="interrupted",
            diff=diff,
        )
    if not _publish(db, yoto, card.card_id, intended, backup["intended_hash"], write):
        return CardResult(
            account_id,
            card.card_id,
            card.title,
            "uncertain",
            error_code="write_uncertain",
            diff=diff,
        )
    return CardResult(account_id, card.card_id, card.title, "restored", diff=diff)


def _publish(db, yoto, card_id, intended, intended_hash, write_id):
    """Publish once and verify the resulting card, even if the response is lost."""
    try:
        yoto.update_content_body(card_id, intended)
    except (sqlite3.Error, InterruptedError):
        raise
    except AuthError:
        return False
    except YotoAPIError as exc:
        if exc.status_code == 429:
            db.set_cooldown("yoto", getattr(exc, "retry_at", int(time.time()) + 60))
        if exc.status_code is not None and 400 <= exc.status_code < 500:
            return False
    except Exception:  # noqa: BLE001, S110 - resolve ambiguous POSTs with a readback
        pass
    try:
        actual = yoto.get_content(card_id)
        actual_hash = remote_fingerprint(actual)
        if actual_hash != intended_hash and not matches_published_content(
            intended, actual
        ):
            return False
    except sqlite3.Error:
        raise
    except YotoAPIError as exc:
        if exc.status_code == 429:
            db.set_cooldown("yoto", getattr(exc, "retry_at", int(time.time()) + 60))
        return False
    except Exception:  # noqa: BLE001 - an unavailable readback leaves the journal unresolved
        return False
    db.confirm_write(write_id, actual_hash)
    return True


def _stage_cover(db, account_id, yoto, playlists):
    cover_source = next((p.cover_image_url for p in playlists if p.cover_image_url), "")
    if not cover_source:
        return ""
    source = stable_url(cover_source)
    cover = db.get_artwork(account_id, "cover", source)
    if not cover:
        cover = yoto.upload_cover_image(cover_source)
        if not cover:
            raise ValueError("missing cover")
        db.stage_artwork(account_id, "cover", source, cover)
    return cover


def _check_yoto_cooldown(db):
    retry_at = db.get_cooldown("yoto") or 0
    if retry_at > time.time():
        error = YotoAPIError("Yoto is rate limited", status_code=429)
        error.retry_at = retry_at
        raise error


def _stage_icon(db, account_id, yoto, image_url):
    if not image_url:
        return ""
    source = stable_url(image_url)
    icon = db.get_artwork(account_id, "icon", source)
    if not icon:
        _check_yoto_cooldown(db)
        icon = yoto.upload_display_icon(image_url)
        if not icon:
            raise UploadError("Missing icon")
        db.stage_artwork(account_id, "icon", source, icon)
    return icon


def _expected_duration_ms(track, match):
    return None if match["youtube_override_id"] else track.duration_ms


def _valid_track_media(
    media, expected_duration_ms, settings, approved_duration_ms=None
):
    return (
        isinstance(media, dict)
        and is_transcoded_sha256(media.get("transcoded_sha256"))
        and re.fullmatch(r"[a-fA-F0-9]{64}", str(media.get("file_sha256", "")))
        and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(media.get("upload_id", "")))
        and type(media.get("duration")) in (int, float)
        and 0 < media["duration"]
        and math.isfinite(media["duration"])
        and (
            expected_duration_ms is None
            or duration_matches(
                media["duration"], expected_duration_ms, approved_duration_ms
            )
        )
        and isinstance(media.get("file_size"), int)
        and 0 < media["file_size"] <= settings.track_max_bytes
        and media.get("channels") in ("mono", "stereo")
        and media.get("format") in ("mp3", "aac", "m4a", "opus", "ogg", "wav", "flac")
    )


def _card_source_fingerprint(playlists, tracks, matches):
    overrides = {
        track_id: match["youtube_override_id"]
        for track_id, match in matches.items()
        if match["youtube_override_id"]
    }
    settings = {"format": "mp3"}
    if overrides:
        settings["youtube_overrides"] = overrides
    approvals = {
        track_id: (
            match["youtube_override_id"] or match["youtube_video_id"],
            match["duration_approval_ms"],
        )
        for track_id, match in matches.items()
        if match["duration_approval_ms"]
    }
    if approvals:
        settings["duration_approvals"] = approvals
    return source_fingerprint(playlists, tracks, settings)


def _track_recipe(match):
    approval = match["duration_approval_ms"]
    source = match["youtube_override_id"] or (
        match["youtube_video_id"] if approval else None
    )
    return audio_recipe(source, approval)


def _upload_track(db, yoto, settings, track, match, stop_requested):
    video_id = match["youtube_override_id"] or match["youtube_video_id"]
    expected_duration_ms = _expected_duration_ms(track, match)
    approval = match["duration_approval_ms"] if expected_duration_ms else None
    try:
        path = download_track(
            track.name,
            track.artist,
            settings.cache_dir / "downloads",
            "mp3",
            track.track_id,
            expected_duration_ms,
            settings.track_max_bytes,
            settings.cache_max_bytes,
            stop_requested,
            youtube_video_id=video_id,
            on_youtube_match=partial(db.record_youtube_match, track.track_id)
            if video_id is None
            else None,
            approved_duration_ms=approval,
        )
        checksum = file_sha256(path)
    except OSError as exc:
        raise DownloadError.media_failure("filesystem_error") from exc

    if stop_requested():
        raise InterruptedError
    upload = yoto.upload_track(
        path,
        poll_interval=settings.sync.transcode_poll_interval,
        poll_max_attempts=settings.sync.transcode_poll_max_attempts,
    )
    media = {
        "upload_id": upload.upload_id,
        "transcoded_sha256": upload.transcoded_sha256,
        "file_sha256": checksum,
        "duration": upload.duration,
        "file_size": upload.file_size,
        "channels": upload.channels,
        "format": upload.format,
    }
    if not _valid_track_media(media, expected_duration_ms, settings, approval):
        raise TranscodeError("Invalid transcoded audio")
    return media


def _yoto_failure(db, exc, step):
    status = exc.status_code
    if status == 429:
        db.set_cooldown("yoto", getattr(exc, "retry_at", int(time.time()) + 60))
    fallback = "source_incomplete"
    if step in {"stage_artwork", "stage_audio"}:
        fallback = "upload_failed"
    if step == "stage_audio":
        if isinstance(exc, TranscodeError):
            step, fallback = "transcode_audio", "transcode_failed"
        elif isinstance(exc, UploadError):
            step = "upload_audio"
    return {
        "error_code": provider_error_code(status, fallback),
        "provider": "yoto",
        "step": step,
        "http_status": status,
    }


def _stage_tracks(
    db,
    account_id,
    card_id,
    yoto,
    settings,
    tracks,
    staged,
    matches,
    stop_requested,
    reporter,
):
    chapters, rows = [], []
    failures = {}
    for track in tracks:
        if stop_requested():
            raise InterruptedError
        title = _chapter_title(track.name, track.artist)
        match = matches[track.track_id]
        step = "stage_artwork"
        try:
            icon = _stage_icon(db, account_id, yoto, track.album_image_url)
            step = "stage_audio"
            media = staged.get(track.track_id)
            if not media:
                _check_yoto_cooldown(db)
                media = _upload_track(db, yoto, settings, track, match, stop_requested)
            chapter = YotoChapter(
                title=title,
                transcoded_sha256=media["transcoded_sha256"],
                duration=media["duration"],
                file_size=media["file_size"],
                channels=media["channels"],
                format=media["format"],
                icon_media_id=icon,
            )
        except (sqlite3.Error, InterruptedError):
            raise
        except DownloadError as exc:
            if exc.detail == "interrupted":
                raise InterruptedError from exc
            failure = {
                "error_code": "download_failed",
                "step": step,
                "download": download_fields(
                    {
                        "detail": exc.detail,
                        "tool": exc.tool,
                        "exit_code": exc.exit_code,
                        "http_status": exc.http_status,
                        "track_title": title,
                        "duration_check": exc.duration_check,
                        "youtube_video_id": exc.youtube_video_id
                        or match["youtube_override_id"]
                        or match["youtube_video_id"],
                    }
                ),
            }
        except AuthError:
            failure = {"error_code": "auth_required", "provider": "yoto", "step": step}
        except YotoAPIError as exc:
            failure = _yoto_failure(db, exc, step)
        except Exception:  # noqa: BLE001 - a track failure must stay local to the track
            failure = {
                "error_code": "upload_failed"
                if step == "stage_artwork"
                else "internal_error",
                "step": step,
            }
        else:
            if stop_requested():
                raise InterruptedError
            override = match["youtube_override_id"]
            db.stage_media(account_id, track.track_id, _track_recipe(match), media)
            chapters.append(chapter)
            rows.append(
                {
                    **media,
                    "track_id": track.track_id,
                    "position": len(rows),
                    "title": track.name,
                    "artist": track.artist,
                    "youtube_override_id": override,
                }
            )
            continue
        failures[track.position] = failure
        if reporter:
            reporter.emit(
                "track_skipped",
                "warning",
                account_id,
                card_id,
                track_title=title,
                **failure,
            )
    return chapters, rows, failures


def sync_account(db, request, reporter, stop_requested, account_id, sp, yoto, settings):
    results = []
    if request.mode == "sync":
        clean_abandoned(settings.cache_dir / "downloads")
    cache = {}
    target = request.target or {}
    _check_yoto_cooldown(db)
    try:
        cards = yoto.list_myo_cards()
        if target.get("backup_id"):
            mappings = [Mapping(card, []) for card in cards]
        else:
            previous = {
                row["card_id"]
                for row in db.list_discoveries(account_id)
                if row["playlist_ids"]
            }
            mappings = []
            for card in cards:
                urls, malformed = parse_links(card.description)
                if urls or malformed:
                    mappings.append(Mapping(card, urls, malformed))
                elif (
                    card.card_id in previous
                    and target.get("card_id", card.card_id) == card.card_id
                    and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", card.card_id)
                ):
                    db.record_discovery(
                        account_id, card.card_id, card.title, [], int(time.time())
                    )
    except YotoAPIError as exc:
        if exc.status_code == 429:
            db.set_cooldown("yoto", getattr(exc, "retry_at", int(time.time()) + 60))
        raise
    selected = [
        mapping
        for mapping in mappings
        if not target.get("card_id") or target["card_id"] == mapping.card.card_id
    ]
    if reporter:
        reporter.emit(
            "account_discovered",
            "info",
            account_id,
            total=len(cards),
            count=len(selected),
            matched=None if target.get("backup_id") else len(mappings),
        )
    for mapping in selected:
        card = mapping.card
        diff = {}
        result = partial(CardResult, account_id, card.card_id, card.title, diff=diff)
        provider, step = "yoto", "reconcile_card"
        try:
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", card.card_id):
                results.append(result("blocked", "manifest_invalid"))
                continue
            if not target.get("backup_id"):
                db.record_discovery(
                    account_id,
                    card.card_id,
                    card.title,
                    [url.rsplit("/", 1)[-1] for url in mapping.spotify_urls],
                    int(time.time()),
                )
            if reporter:
                reporter.emit(
                    "card_planning", "info", account_id, card.card_id, stage="planning"
                )
            if stop_requested():
                results.append(result("blocked", "interrupted"))
                continue
            if target.get("backup_id"):
                if not reconcile_card(db, yoto, account_id, card.card_id):
                    results.append(result("uncertain", "write_uncertain"))
                    continue
                step = "restore_card"
                results.append(
                    _restore(
                        db, request, account_id, card, yoto, stop_requested, reporter
                    )
                )
                continue
            if mapping.malformed or not mapping.spotify_urls:
                results.append(result("blocked", "source_incomplete"))
                continue
            retry_write = None
            if not reconcile_card(db, yoto, account_id, card.card_id):
                pending = db.unresolved(account_id, card.card_id)
                if (
                    len(pending) != 1
                    or pending[0].get("reconciliation") != "unconfirmed"
                ):
                    results.append(result("uncertain", "write_uncertain"))
                    continue
                retry_write = pending[0]
            cooldown = next(
                (
                    name
                    for name in ("spotify", "yoto")
                    if (db.get_cooldown(name) or 0) > time.time()
                ),
                None,
            )
            if cooldown:
                results.append(
                    result(
                        "blocked",
                        "rate_limited",
                        provider=cooldown,
                        step="read_playlist"
                        if cooldown == "spotify"
                        else "read_card_content",
                    )
                )
                continue
            provider, step = "spotify", "read_playlist"
            playlists = []
            for url in mapping.spotify_urls:
                if url not in cache:
                    playlist = fetch_playlist(sp, url)
                    db.record_spotify_tracks(playlist.tracks)
                    cache[url] = playlist
                playlists.append(cache[url])
            tracks = _merge(playlists)
            if not tracks or any(not p.tracks for p in playlists):
                results.append(
                    result("blocked", "source_incomplete", provider=provider, step=step)
                )
                continue
            provider, step = "yoto", "read_card_content"
            remote = yoto.get_content(card.card_id)
            before = writable_content(remote)
            if (
                not isinstance(before.get("title"), str)
                or not isinstance(before.get("content"), dict)
                or not isinstance(before.get("metadata"), dict)
                or before["metadata"].get("description", "") != card.description
                or not isinstance(before["content"].get("chapters"), list)
            ):
                results.append(
                    result("blocked", "manifest_invalid", provider=provider, step=step)
                )
                continue
            before_hash = remote_fingerprint(before)
            if retry_write and before_hash != retry_write["before_hash"]:
                results.append(result("uncertain", "write_uncertain"))
                continue
            confirmed = db.get_confirmed_card(account_id, card.card_id)
            track_ids = [track.track_id for track in tracks]
            matches = db.get_youtube_matches(track_ids)
            fp = _card_source_fingerprint(playlists, tracks, matches)
            diff.update(
                _card_diff(
                    before,
                    playlists[0].name,
                    [
                        (_chapter_title(track.name, track.artist), track.track_id)
                        for track in tracks
                    ],
                    db.get_confirmed_tracks(account_id, card.card_id)
                    if confirmed
                    else (),
                )
            )
            if reporter:
                reporter.emit(
                    "card_planned", "info", account_id, card.card_id, plan=diff
                )
            if request.mode == "restore":
                results.append(result("blocked", "restore_unavailable"))
                continue
            if (
                request.mode != "preview"
                and not retry_write
                and confirmed
                and confirmed.get("input_fingerprint") == fp
                and confirmed.get("remote_fingerprint") == before_hash
            ):
                results.append(result("unchanged", counts={"tracks": len(tracks)}))
                continue
            if request.mode == "preview":
                results.append(result("previewed", counts={"tracks": len(tracks)}))
                continue
            if stop_requested():
                results.append(result("blocked", "interrupted"))
                continue
            step = "stage_artwork"
            try:
                cover = _stage_cover(db, account_id, yoto, playlists)
            except (sqlite3.Error, AuthError, YotoAPIError, InterruptedError):
                raise
            except Exception:  # noqa: BLE001 - fail closed across provider boundaries
                results.append(result("blocked", "upload_failed", step=step))
                continue
            staged = {
                t.track_id: media
                for t in tracks
                if _valid_track_media(
                    media := db.get_staged_audio(
                        account_id,
                        t.track_id,
                        _track_recipe(matches[t.track_id]),
                    ),
                    _expected_duration_ms(t, matches[t.track_id]),
                    settings,
                    matches[t.track_id]["duration_approval_ms"],
                )
            }
            if reporter:
                reporter.emit(
                    "card_staging",
                    "info",
                    account_id,
                    card.card_id,
                    stage="staging",
                    total=len(tracks),
                    reuse=len(staged),
                    plan=diff,
                )
            step = "stage_audio"
            chapters, rows, failures = _stage_tracks(
                db,
                account_id,
                card.card_id,
                yoto,
                settings,
                tracks,
                staged,
                matches,
                stop_requested,
                reporter,
            )
            if stop_requested():
                results.append(result("blocked", "interrupted"))
                continue
            counts = {"tracks": len(chapters)}
            track_failure = next(iter(failures.values()), None)
            if failures:
                diff["failed_positions"] = list(failures)
                diff["track_failures"] = {
                    str(position): track_failure_fields(failure)
                    for position, failure in failures.items()
                }
                counts["skipped"] = len(failures)
            if not chapters:
                results.append(result("failed", counts=counts, **track_failure))
                continue
            payload = YotoContentPayload(
                card_id=card.card_id,
                title=playlists[0].name,
                chapters=chapters,
                description=card.description,
                cover_image_url=cover,
            )
            intended = _build_content_body(payload)
            # Preserve unrelated writable metadata and existing artwork.
            intended["metadata"] = {
                **before.get("metadata", {}),
                **intended["metadata"],
            }
            intended["content"] = {
                **before["content"],
                **intended["content"],
                "config": {
                    **before["content"].get("config", {}),
                    **intended["content"]["config"],
                },
            }
            provider, step = "spotify", "recheck_playlist"
            rechecked = [fetch_playlist(sp, url) for url in mapping.spotify_urls]
            if (
                _card_source_fingerprint(
                    rechecked, _merge(rechecked), db.get_youtube_matches(track_ids)
                )
                != fp
            ):
                results.append(result("blocked", "source_incomplete"))
                continue
            provider, step = "yoto", "recheck_card_content"
            if remote_fingerprint(yoto.get_content(card.card_id)) != before_hash:
                results.append(result("blocked", "remote_changed"))
                continue
            if stop_requested():
                results.append(result("blocked", "interrupted"))
                continue
            intended_hash = remote_fingerprint(intended)
            if (
                track_failure
                and not retry_write
                and confirmed
                and confirmed["remote_fingerprint"] == before_hash
                and (
                    intended_hash == before_hash
                    or matches_published_content(intended, before)
                )
            ):
                results.append(result("partial", counts=counts, **track_failure))
                continue
            local = {
                # Retry skipped tracks even if the Spotify playlist stays the same.
                "input_fingerprint": None if track_failure else fp,
                "remote_fingerprint": intended_hash,
                "manifest_version": MANIFEST_VERSION,
                "tracks": rows,
            }
            write_id = db.prepare_write(
                account_id,
                card.card_id,
                request.id,
                "sync",
                before,
                intended,
                local,
                before_hash,
                intended_hash,
                supersedes=retry_write["id"] if retry_write else None,
            )
            if write_id is None:
                results.append(result("uncertain", "write_uncertain"))
                continue
            if stop_requested():
                db.mark_write(write_id, "unconfirmed")
                results.append(result("blocked", "interrupted"))
                continue
            if reporter:
                reporter.emit(
                    "card_publishing",
                    "info",
                    account_id,
                    card.card_id,
                    stage="publishing",
                )
            if not _publish(db, yoto, card.card_id, intended, intended_hash, write_id):
                results.append(result("uncertain", "write_uncertain"))
                continue
            if track_failure:
                results.append(result("partial", counts=counts, **track_failure))
            else:
                results.append(result("updated", counts=counts))
        except sqlite3.Error:
            raise
        except InterruptedError:
            results.append(result("blocked", "interrupted"))
        except SpotifyError as exc:
            status = getattr(exc, "status_code", None)
            if status == 429:
                db.set_cooldown(
                    "spotify", getattr(exc, "retry_at", int(time.time()) + 60)
                )
            results.append(
                result(
                    "failed",
                    provider_error_code(status, "source_incomplete"),
                    provider="spotify",
                    step=step,
                    http_status=status,
                )
            )
        except AuthError:
            results.append(
                result("failed", "auth_required", provider=provider, step=step)
            )
        except YotoAPIError as exc:
            results.append(result("failed", **_yoto_failure(db, exc, step)))
        except Exception:  # noqa: BLE001 - fail closed across provider boundaries
            results.append(result("failed", "internal_error"))
    return results
