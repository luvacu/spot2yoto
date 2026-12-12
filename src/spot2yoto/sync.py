"""Card planning and journal-first publication."""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from spot2yoto.contracts import CardResult
from spot2yoto.download import RECIPE, clean_abandoned, download_track
from spot2yoto.exceptions import DownloadError, SpotifyError, YotoAPIError
from spot2yoto.manifest import (
    MANIFEST_VERSION,
    remote_fingerprint,
    source_fingerprint,
    stable_url,
    writable_content,
)
from spot2yoto.models import YotoChapter, YotoContentPayload
from spot2yoto.recovery import reconcile_card
from spot2yoto.spotify import fetch_playlist
from spot2yoto.yoto_client import _build_content_body, file_sha256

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


def _restore(db, request, account_id, card, yoto, stop_requested):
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
    diff = {
        "before_titles": [c.get("title", "") for c in before["content"]["chapters"]],
        "after_titles": [c.get("title", "") for c in chapters],
        "before_title": before.get("title", ""),
        "after_title": intended.get("title", ""),
    }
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
        "restore_hold": True,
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
    try:
        response = yoto.update_content_body(card.card_id, intended)
        if (
            not isinstance(response, dict)
            or response.get("cardId", response.get("card", {}).get("cardId"))
            != card.card_id
        ):
            raise ValueError("publication response mismatch")
        if (
            remote_fingerprint(yoto.get_content(card.card_id))
            != backup["intended_hash"]
        ):
            raise ValueError
        db.confirm_write(write)
    except sqlite3.Error:
        raise
    except YotoAPIError as exc:
        if exc.status_code == 429:
            db.set_cooldown("yoto", getattr(exc, "retry_at", int(time.time()) + 60))
        return CardResult(
            account_id,
            card.card_id,
            card.title,
            "uncertain",
            error_code="write_uncertain",
            diff=diff,
        )
    except Exception:  # noqa: BLE001 - fail closed across provider boundaries
        return CardResult(
            account_id,
            card.card_id,
            card.title,
            "uncertain",
            error_code="write_uncertain",
            diff=diff,
        )
    return CardResult(account_id, card.card_id, card.title, "restored", diff=diff)



def _stage_artwork(db, account_id, yoto, playlists, tracks, stop_requested):
    cover_source = next(
        (p.cover_image_url for p in playlists if p.cover_image_url), ""
    )
    cover = ""
    icons = {}
    if cover_source:
        cover = db.get_artwork(
            account_id, "cover", stable_url(cover_source)
        )
        if not cover:
            cover = yoto.upload_cover_image(cover_source)
            if not cover:
                raise ValueError("missing cover")
            db.stage_artwork(
                account_id, "cover", stable_url(cover_source), cover
            )
    for track in tracks:
        if stop_requested():
            raise InterruptedError
        if track.album_image_url:
            if track.album_image_url not in icons:
                icon = db.get_artwork(
                    account_id, "icon", stable_url(track.album_image_url)
                )
                if not icon:
                    icon = yoto.upload_display_icon(track.album_image_url)
                    if icon:
                        db.stage_artwork(
                            account_id,
                            "icon",
                            stable_url(track.album_image_url),
                            icon,
                        )
                icons[track.album_image_url] = icon
            if not icons[track.album_image_url]:
                raise ValueError("missing icon")
    return cover, icons


def _stage_tracks(db, account_id, yoto, settings, tracks, icons, stop_requested):
    chapters, rows = [], []
    for track in tracks:
        if stop_requested():
            raise InterruptedError
        media = db.get_staged_audio(account_id, track.track_id, RECIPE)
        if not media:
            path = download_track(
                track.name,
                track.artist,
                settings.cache_dir / "downloads",
                "mp3",
                track.track_id,
                track.duration_ms,
                settings.track_max_bytes,
                settings.cache_max_bytes,
                stop_requested,
            )
            upload = yoto.upload_track(
                path,
                poll_interval=settings.sync.transcode_poll_interval,
                poll_max_attempts=settings.sync.transcode_poll_max_attempts,
            )
            media = {
                "upload_id": upload.upload_id,
                "transcoded_sha256": upload.transcoded_sha256,
                "file_sha256": file_sha256(path),
                "duration": upload.duration,
                "file_size": upload.file_size,
                "channels": upload.channels,
                "format": upload.format,
            }
        if (
            not re.fullmatch(
                r"[a-fA-F0-9]{64}", str(media.get("transcoded_sha256", ""))
            )
            or not re.fullmatch(
                r"[a-fA-F0-9]{64}", str(media.get("file_sha256", ""))
            )
            or not re.fullmatch(
                r"[A-Za-z0-9_-]{1,128}", str(media.get("upload_id", ""))
            )
            or not isinstance(media.get("duration"), (int, float))
            or media["duration"] <= 0
            or abs(media["duration"] - track.duration_ms / 1000)
            > max(15, track.duration_ms / 10000)
            or not isinstance(media.get("file_size"), int)
            or not 0 < media["file_size"] <= settings.track_max_bytes
            or media.get("channels") not in ("mono", "stereo")
            or media.get("format")
            not in ("mp3", "aac", "m4a", "opus", "ogg", "wav", "flac")
        ):
            raise ValueError("invalid media")
        if stop_requested():
            raise InterruptedError
        db.stage_media(account_id, track.track_id, RECIPE, media)
        chapters.append(
            YotoChapter(
                title=f"{track.name} - {track.artist.split(',')[0].strip()}",
                transcoded_sha256=media["transcoded_sha256"],
                duration=media["duration"],
                file_size=media["file_size"],
                channels=media["channels"],
                format=media["format"],
                icon_media_id=icons.get(track.album_image_url, ""),
            )
        )
        rows.append(
            {
                **media,
                "track_id": track.track_id,
                "position": track.position,
                "title": track.name,
                "artist": track.artist,
            }
        )
    return chapters, rows

def sync_account(db, request, reporter, stop_requested, account_id, sp, yoto, settings):
    results = []
    if request.mode == "sync":
        clean_abandoned(settings.cache_dir / "downloads")
    cache = {}
    target = request.target or {}
    if (db.get_cooldown("yoto") or 0) > time.time():
        raise YotoAPIError("Yoto is rate limited", status_code=429)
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
                elif card.card_id in previous and re.fullmatch(
                    r"[A-Za-z0-9_-]{1,128}", card.card_id
                ):
                    db.record_discovery(
                        account_id, card.card_id, card.title, [], int(time.time())
                    )
    except YotoAPIError as exc:
        if exc.status_code == 429:
            db.set_cooldown("yoto", getattr(exc, "retry_at", int(time.time()) + 60))
        raise
    for mapping in mappings:
        card = mapping.card
        if target.get("card_id") and target["card_id"] != card.card_id:
            continue

        def result(outcome, error=None, *, _card=card, **kw):
            return CardResult(
                account_id, _card.card_id, _card.title, outcome, error_code=error, **kw
            )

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
                results.append(
                    _restore(db, request, account_id, card, yoto, stop_requested)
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
            if (db.get_cooldown("spotify") or 0) > time.time() or (
                db.get_cooldown("yoto") or 0
            ) > time.time():
                results.append(result("blocked", "rate_limited"))
                continue
            playlists = []
            for url in mapping.spotify_urls:
                if url not in cache:
                    cache[url] = fetch_playlist(sp, url)
                playlists.append(cache[url])
            tracks = _merge(playlists)
            if not tracks or any(not p.tracks for p in playlists):
                results.append(result("blocked", "source_incomplete"))
                continue
            remote = yoto.get_content(card.card_id)
            before = writable_content(remote)
            if (
                not isinstance(before.get("title"), str)
                or not isinstance(before.get("content"), dict)
                or not isinstance(before.get("metadata"), dict)
                or before["metadata"].get("description", "") != card.description
                or not isinstance(before["content"].get("chapters"), list)
            ):
                results.append(result("blocked", "manifest_invalid"))
                continue
            before_hash = remote_fingerprint(before)
            confirmed = db.get_confirmed_card(account_id, card.card_id)
            old = db.get_confirmed_tracks(account_id, card.card_id)
            old_ids = [t["track_id"] for t in old]
            new_ids = [t.track_id for t in tracks]
            fp = source_fingerprint(playlists, tracks, {"format": "mp3"})
            diff = {
                "added": [x for x in new_ids if x not in old_ids],
                "removed": [x for x in old_ids if x not in new_ids],
                "order_changed": old_ids != new_ids,
                "track_titles": {t.track_id: t.name for t in tracks},
                "before_titles": [
                    c.get("title", "")
                    for c in before["content"]["chapters"]
                    if isinstance(c, dict)
                ],
                "after_titles": [
                    f"{t.name} - {t.artist.split(chr(44))[0].strip()}" for t in tracks
                ],
                "before_title": before["title"],
                "after_title": playlists[0].name,
            }
            if request.mode == "restore":
                results.append(result("blocked", "restore_unavailable"))
                continue
            if (
                request.mode != "preview"
                and not request.review_id
                and not retry_write
                and confirmed
                and confirmed.get("input_fingerprint") == fp
                and confirmed.get("remote_fingerprint") == before_hash
            ):
                results.append(
                    result("unchanged", counts={"tracks": len(tracks)}, diff=diff)
                )
                continue
            existing_chapters = before.get("content", {}).get("chapters", [])
            requires_review = (
                bool(retry_write)
                or (not confirmed and bool(existing_chapters))
                or (confirmed and confirmed.get("remote_fingerprint") != before_hash)
                or (old_ids and len(diff["removed"]) * 2 >= len(old_ids))
                or (confirmed and confirmed.get("restore_hold"))
            )
            if request.mode == "preview":
                if requires_review:
                    context = db.review_context(account_id)
                    scope = {
                        **context,
                        "account_id": account_id,
                        "card_id": card.card_id,
                        "input_fingerprint": fp,
                        "remote_hash": before_hash,
                        "operation": "sync",
                        "retry_write_id": retry_write["id"] if retry_write else None,
                    }
                    diff["review_id"] = db.create_review(scope, int(time.time()) + 900)
                results.append(
                    result("previewed", counts={"tracks": len(tracks)}, diff=diff)
                )
                continue
            if requires_review or request.review_id:
                review = db.get_review(request.review_id) if request.review_id else None
                expected = {
                    **db.review_context(account_id),
                    "account_id": account_id,
                    "card_id": card.card_id,
                    "input_fingerprint": fp,
                    "remote_hash": before_hash,
                    "operation": "sync",
                    "retry_write_id": retry_write["id"] if retry_write else None,
                }
                if (
                    not review
                    or not review["consumed"]
                    or review["expires_at"] <= int(time.time())
                    or review["scope"] != expected
                ):
                    results.append(result("blocked", "review_required", diff=diff))
                    continue
            if stop_requested():
                results.append(result("blocked", "interrupted", diff=diff))
                continue
            try:
                cover, icons = _stage_artwork(db, account_id, yoto, playlists, tracks, stop_requested)
            except InterruptedError:
                results.append(result("blocked", "interrupted", diff=diff))
                continue
            except (sqlite3.Error, YotoAPIError):
                raise
            except Exception:  # noqa: BLE001 - fail closed across provider boundaries
                results.append(result("blocked", "upload_failed", diff=diff))
                continue
            if reporter:
                reporter.emit(
                    "card_staging",
                    "info",
                    account_id,
                    card.card_id,
                    stage="staging",
                    total=len(tracks),
                )
            chapters, rows = _stage_tracks(db, account_id, yoto, settings, tracks, icons, stop_requested)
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
            if remote_fingerprint(yoto.get_content(card.card_id)) != before_hash:
                results.append(result("blocked", "remote_changed", diff=diff))
                continue
            rechecked = [fetch_playlist(sp, url) for url in mapping.spotify_urls]
            if (
                source_fingerprint(rechecked, _merge(rechecked), {"format": "mp3"})
                != fp
            ):
                results.append(result("blocked", "source_incomplete", diff=diff))
                continue
            if stop_requested():
                results.append(result("blocked", "interrupted"))
                continue
            intended_hash = remote_fingerprint(intended)
            local = {
                "input_fingerprint": fp,
                "remote_fingerprint": intended_hash,
                "manifest_version": MANIFEST_VERSION,
                "tracks": rows,
            }
            if (requires_review or request.review_id) and (
                review["expires_at"] <= int(time.time())
                or {k: review["scope"][k] for k in db.review_context(account_id)}
                != db.review_context(account_id)
            ):
                results.append(result("blocked", "review_required", diff=diff))
                continue
            if retry_write and not db.abandon_unconfirmed(
                retry_write["id"], request.review_id
            ):
                results.append(result("uncertain", "write_uncertain", diff=diff))
                continue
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
            )
            if stop_requested():
                db.mark_write(write_id, "unconfirmed")
                results.append(result("blocked", "interrupted", diff=diff))
                continue
            if reporter:
                reporter.emit(
                    "card_publishing",
                    "info",
                    account_id,
                    card.card_id,
                    stage="publishing",
                )
            try:
                response = yoto.update_content_body(card.card_id, intended)
                if (
                    not isinstance(response, dict)
                    or response.get("cardId", response.get("card", {}).get("cardId"))
                    != card.card_id
                ):
                    raise ValueError("publication response mismatch")
                if remote_fingerprint(yoto.get_content(card.card_id)) != intended_hash:
                    raise ValueError("readback mismatch")
                db.confirm_write(write_id)
            except sqlite3.Error:
                raise
            except YotoAPIError as exc:
                if exc.status_code == 429:
                    db.set_cooldown(
                        "yoto", getattr(exc, "retry_at", int(time.time()) + 60)
                    )
                results.append(result("uncertain", "write_uncertain", diff=diff))
                continue
            except Exception:  # noqa: BLE001 - fail closed across provider boundaries
                results.append(result("uncertain", "write_uncertain", diff=diff))
                continue
            results.append(result("updated", counts={"tracks": len(tracks)}, diff=diff))
        except sqlite3.Error:
            raise
        except InterruptedError:
            results.append(result("blocked", "interrupted"))
        except SpotifyError as exc:
            if getattr(exc, "status_code", None) == 429:
                db.set_cooldown(
                    "spotify", getattr(exc, "retry_at", int(time.time()) + 60)
                )
                results.append(result("failed", "rate_limited"))
            else:
                results.append(
                    result(
                        "failed",
                        "download_failed"
                        if isinstance(exc, DownloadError)
                        else "source_incomplete",
                    )
                )
        except YotoAPIError as exc:
            if exc.status_code == 429:
                db.set_cooldown("yoto", getattr(exc, "retry_at", int(time.time()) + 60))
                results.append(result("failed", "rate_limited"))
            else:
                results.append(result("failed", "upload_failed"))
        except Exception:  # noqa: BLE001 - fail closed across provider boundaries
            results.append(result("failed", "internal_error"))
    return results
