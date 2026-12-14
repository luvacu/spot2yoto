"""Yoto API client — upload flow, cards, content CRUD."""

from __future__ import annotations

import hashlib
import mimetypes
import random
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Self

import httpx

from spot2yoto.exceptions import TranscodeError, UploadError, YotoAPIError
from spot2yoto.models import (
    YotoCard,
    YotoContentPayload,
    YotoTranscodeResult,
    YotoUploadUrl,
)

API_BASE = "https://api.yotoplay.com"
MAX_RETRY_AFTER = 60


class YotoClient:
    def __init__(self, access_token):
        self._access_token = access_token
        self._client = httpx.Client(
            base_url=API_BASE,
            headers={"Authorization": f"Bearer {access_token(False)}"},
            timeout=httpx.Timeout(connect=10, read=60, write=120, pool=10),
            follow_redirects=False,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _refresh_if_expired(self, force: bool = False) -> None:
        self._client.headers["Authorization"] = f"Bearer {self._access_token(force)}"

    def _request(self, method: str, path: str, **kwargs: Any) -> dict:
        self._refresh_if_expired()
        max_retries = 3
        for attempt in range(max_retries):
            try:
                resp = self._client.request(method, path, **kwargs)
            except httpx.HTTPError as exc:
                if method == "GET" and attempt < max_retries - 1:
                    time.sleep(min(2**attempt + random.random(), 5))
                    continue
                raise YotoAPIError("Yoto request unavailable") from exc
            if (
                method == "GET"
                and resp.status_code in (500, 502, 503, 504)
                and attempt < max_retries - 1
            ):
                time.sleep(min(2**attempt + random.random(), 5))
                continue
            # Check for rate limit in body regardless of status code —
            # Yoto sometimes returns rate limits with non-429 status codes
            body_retry = _parse_retry_after(resp, fallback=0)
            if body_retry > MAX_RETRY_AFTER:
                _raise_rate_limit_error(body_retry)
            if resp.status_code == 429 and method != "GET":
                raise YotoAPIError("Yoto rate limited the request", status_code=429)
            if resp.status_code == 429:
                retry_after = body_retry or 2**attempt
                if retry_after > MAX_RETRY_AFTER:
                    _raise_rate_limit_error(retry_after)
                time.sleep(retry_after)
                continue
            if (
                resp.status_code == 401
                and self._access_token
                and method == "GET"
                and attempt < max_retries - 1
            ):
                self._refresh_if_expired(force=True)
                continue
            ok = {200, 201} if method == "POST" else {200}
            if resp.status_code not in ok:
                raise YotoAPIError(
                    f"Yoto request failed ({resp.status_code})",
                    status_code=resp.status_code,
                )
            return resp.json()
        raise YotoAPIError(
            f"{method} {path} failed after {max_retries} retries", status_code=429
        )

    def _get(self, path: str, **kwargs: Any) -> dict:
        return self._request("GET", path, **kwargs)

    def _post(self, path: str, **kwargs: Any) -> dict:
        return self._request("POST", path, **kwargs)

    # --- Cards ---

    def list_cards(self) -> list[YotoCard]:
        """List all cards in the family library."""
        data = self._get("/card/family/library")
        cards = []
        for c in data.get("cards", []):
            card_data = c.get("card", {})
            cards.append(
                YotoCard(
                    card_id=c["cardId"],
                    title=card_data.get("title", ""),
                    description=card_data.get("metadata", {}).get("description", ""),
                )
            )
        return cards

    def list_myo_cards(self) -> list[YotoCard]:
        """List only user-created MYO cards."""
        from urllib.parse import urlsplit

        cards = []
        path = "/content/mine"
        seen = set()
        for _ in range(1000):
            if path in seen:
                raise YotoAPIError("Repeated card page")
            seen.add(path)
            data = self._get(path)
            entries = data.get("cards")
            if not isinstance(entries, list):
                raise YotoAPIError("Incomplete card listing")
            for c in entries:
                if not isinstance(c, dict) or not isinstance(c.get("cardId"), str):
                    raise YotoAPIError("Invalid card listing")
                cards.append(
                    YotoCard(
                        card_id=c["cardId"],
                        title=c.get("title", ""),
                        description=c.get("metadata", {}).get("description", ""),
                    )
                )
            next_page = data.get("next")
            if not next_page:
                return cards
            parsed = urlsplit(next_page)
            if (
                parsed.scheme != "https"
                or parsed.hostname != "api.yotoplay.com"
                or parsed.username
                or parsed.password
                or parsed.port not in (None, 443)
                or parsed.path != "/content/mine"
            ):
                raise YotoAPIError("Invalid card continuation")
            path = parsed.path + ("?" + parsed.query if parsed.query else "")
        raise YotoAPIError("Too many card pages")

    def get_card(self, card_id: str) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", card_id):
            raise YotoAPIError("Invalid card ID")
        return self._get(f"/card/{card_id}")

    def get_content(self, card_id: str) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", card_id):
            raise YotoAPIError("Invalid card ID")
        return self._get(f"/content/{card_id}")

    # --- Cover image ---

    def upload_cover_image(self, image_url: str) -> str:
        """Upload a cover image to Yoto via URL. Returns the Yoto media URL."""
        _download_image(image_url)
        data = self._post(
            "/media/coverImage/user/me/upload",
            params={"autoconvert": "true", "coverType": "myo", "imageUrl": image_url},
        )
        media_url = data.get("coverImage", {}).get("mediaUrl", "")
        if not isinstance(media_url, str):
            raise UploadError("Invalid cover metadata")
        from urllib.parse import urlsplit

        if urlsplit(media_url).query or urlsplit(media_url).fragment:
            raise UploadError("Invalid cover metadata")
        _validate_media_url(media_url, ("yoto.io", "yotoplay.com"))
        return media_url

    def upload_display_icon(self, image_url: str) -> str:
        """Upload a 16x16 display icon to Yoto from a URL. Returns the media ID."""
        # Download the image first, then upload bytes
        content_type, image_data = _download_image(image_url)
        data = self._post(
            "/media/displayIcons/user/me/upload",
            params={"autoConvert": "true"},
            content=image_data,
            headers={"Content-Type": content_type},
        )
        media_id = data.get("displayIcon", {}).get("mediaId", "")
        if not isinstance(media_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,128}", media_id
        ):
            raise UploadError("Invalid icon metadata")
        return media_id

    # --- Upload flow (4 steps) ---

    def get_upload_url(self, file_path: Path) -> YotoUploadUrl:
        sha = file_sha256(file_path)
        data = self._get(
            "/media/transcode/audio/uploadUrl",
            params={"sha256": sha, "filename": file_path.name},
        )
        upload = data.get("upload", data)
        return YotoUploadUrl(
            upload_url=upload.get("uploadUrl", ""),
            upload_id=upload["uploadId"],
        )

    def upload_file(self, upload_url: str, file_path: Path) -> None:
        destination, host = _validate_media_url(
            upload_url, ("storage.googleapis.com", "amazonaws.com")
        )
        with (
            open(file_path, "rb") as f,
            httpx.Client(
                trust_env=False, follow_redirects=False, timeout=120.0
            ) as client,
        ):
            resp = client.put(
                destination,
                content=f,
                headers={
                    "Host": host,
                    "Content-Type": _audio_content_type(file_path),
                    "Content-Length": str(file_path.stat().st_size),
                },
                extensions={"sni_hostname": host},
            )
        if resp.status_code not in (200, 201):
            raise UploadError(
                f"File upload failed ({resp.status_code})",
                status_code=resp.status_code,
            )

    def poll_transcode(
        self,
        upload_id: str,
        interval: int = 2,
        max_attempts: int = 60,
    ) -> YotoTranscodeResult:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", upload_id):
            raise TranscodeError("Invalid upload ID")
        path = f"/media/upload/{upload_id}/transcoded"
        deadline = time.monotonic() + min(max_attempts * max(interval, 1) + 60, 300)
        for attempt in range(max_attempts):
            if time.monotonic() >= deadline:
                break
            self._refresh_if_expired()
            try:
                resp = self._client.get(path, params={"loudnorm": "false"})
            except httpx.HTTPError as exc:
                raise TranscodeError("Transcode check unavailable") from exc
            if resp.status_code == 401:
                self._refresh_if_expired(force=True)
                continue
            body_retry = _parse_retry_after(resp, fallback=0)
            if body_retry > MAX_RETRY_AFTER:
                _raise_rate_limit_error(body_retry)
            if resp.status_code == 429:
                retry_after = body_retry or 2 ** min(attempt, 5)
                if retry_after > MAX_RETRY_AFTER:
                    _raise_rate_limit_error(retry_after)
                time.sleep(retry_after)
                continue
            if resp.status_code == 202:
                # Still transcoding
                time.sleep(interval)
                continue
            if resp.status_code != 200:
                raise TranscodeError(
                    f"Transcode check failed ({resp.status_code})",
                    status_code=resp.status_code,
                )
            data = resp.json()
            transcode = data.get("transcode", data)
            sha = transcode.get("transcodedSha256")
            if sha:
                info = transcode.get("transcodedInfo", {})
                required = ("duration", "fileSize", "channels", "format")
                missing = [name for name in required if info.get(name) in (None, "")]
                if missing:
                    raise TranscodeError(
                        "Yoto transcode completed without required media metadata: "
                        + ", ".join(missing),
                        status_code=None,
                    )
                if (
                    not is_transcoded_sha256(sha)
                    or not isinstance(info["duration"], (int, float))
                    or info["duration"] <= 0
                    or not isinstance(info["fileSize"], int)
                    or info["fileSize"] <= 0
                    or _normalise_channels(info["channels"]) not in ("mono", "stereo")
                    or not isinstance(info["format"], str)
                    or not info["format"]
                ):
                    raise TranscodeError("Invalid transcode metadata")
                return YotoTranscodeResult(
                    upload_id=upload_id,
                    transcoded_sha256=sha,
                    duration=info.get("duration", 0),
                    file_size=info.get("fileSize", 0),
                    channels=_normalise_channels(info.get("channels", "stereo")),
                    format=info.get("format", ""),
                )
            time.sleep(interval)
        raise TranscodeError(
            f"Transcode timed out for upload {upload_id}",
            status_code=None,
        )

    def upload_track(
        self,
        file_path: Path,
        poll_interval: int = 2,
        poll_max_attempts: int = 60,
    ) -> YotoTranscodeResult:
        url_info = self.get_upload_url(file_path)
        if url_info.upload_url:
            self.upload_file(url_info.upload_url, file_path)
        # If upload_url is empty, file already exists on Yoto servers
        return self.poll_transcode(
            url_info.upload_id,
            interval=poll_interval,
            max_attempts=poll_max_attempts,
        )

    # --- Content ---

    def update_content_body(self, card_id: str, body: dict) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", card_id):
            raise YotoAPIError("Invalid card ID")
        return self._post("/content", json={**body, "cardId": card_id})

    def create_card_content(self, payload: YotoContentPayload) -> dict:
        """Create a new MYO card with content."""
        body = _build_content_body(payload)
        return self._post("/content", json=body)

    def update_card_content(self, payload: YotoContentPayload) -> dict:
        """Update an existing MYO card's content (cardId in body, POST /content)."""
        body = _build_content_body(payload)
        body["cardId"] = payload.card_id
        return self._post("/content", json=body)


_RETRY_BODY_RE = re.compile(r"after:\s*(\d+)\s*s", re.IGNORECASE)


def _parse_retry_after(resp: httpx.Response, fallback: int) -> int:
    """Extract retry-after seconds from header or response body."""
    header = resp.headers.get("Retry-After")
    if header:
        try:
            return int(header)
        except ValueError:
            pass
    # Yoto sometimes puts "Retry will occur after: 60127 s" in the body
    match = _RETRY_BODY_RE.search(resp.text)
    if match:
        return int(match.group(1))
    return fallback


def _raise_rate_limit_error(retry_after: int) -> None:
    """Raise a friendly rate-limit error with a human-readable retry time."""
    retry_at = datetime.now(UTC) + timedelta(seconds=retry_after)
    local_retry = retry_at.astimezone().strftime("%Y-%m-%d %H:%M %Z")
    hours, remainder = divmod(retry_after, 3600)
    minutes = remainder // 60
    if hours:
        human = f"{hours}h {minutes}m"
    else:
        human = f"{minutes}m"
    error = YotoAPIError(
        f"Yoto rate limit exceeded. Try again in {human} (around {local_retry}).",
        status_code=429,
    )
    error.retry_at = int(retry_at.timestamp())
    raise error


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            h.update(chunk)
    return h.hexdigest()


def is_transcoded_sha256(value: object) -> bool:
    """Accept Yoto's unpadded base64url digest and older hex values."""
    return isinstance(value, str) and bool(
        re.fullmatch(r"[A-Za-z0-9_-]{43}|[a-fA-F0-9]{64}", value)
    )


def _audio_content_type(path: Path) -> str:
    """Return the source file MIME type required by Yoto's upload endpoint."""
    audio_types = {
        ".aac": "audio/aac",
        ".flac": "audio/flac",
        ".m4a": "audio/mp4",
        ".mp3": "audio/mpeg",
        ".ogg": "audio/ogg",
        ".opus": "audio/opus",
        ".wav": "audio/wav",
    }
    if path.suffix.lower() in audio_types:
        return audio_types[path.suffix.lower()]
    guessed, _ = mimetypes.guess_type(path.name)
    return guessed or "application/octet-stream"


def _normalise_channels(value: object) -> str:
    """Normalise old numeric transcode responses to Yoto's manifest schema."""
    if value in (1, "1", "mono"):
        return "mono"
    if value in (2, "2", "stereo"):
        return "stereo"
    return str(value)


def _build_content_body(payload: YotoContentPayload) -> dict:
    chapters = []
    total_duration = 0
    total_file_size = 0
    for i, ch in enumerate(payload.chapters):
        key = str(i + 1).zfill(2)
        track = {
            "key": key,
            "title": ch.title,
            "trackUrl": f"yoto:#{ch.transcoded_sha256}",
            "duration": ch.duration,
            "fileSize": ch.file_size,
            "channels": ch.channels,
            "format": ch.format,
            "type": "audio",
            "overlayLabel": key,
        }
        chapter_entry: dict = {
            "key": key,
            "title": ch.title,
            "overlayLabel": key,
            "duration": ch.duration,
            "fileSize": ch.file_size,
            "tracks": [track],
        }
        if ch.icon_media_id:
            icon_ref = f"yoto:#{ch.icon_media_id}"
            track["display"] = {"icon16x16": icon_ref}
            chapter_entry["display"] = {"icon16x16": icon_ref}
        chapters.append(chapter_entry)
        total_duration += ch.duration
        total_file_size += ch.file_size
    body: dict = {
        "title": payload.title,
        "content": {
            "chapters": chapters,
            "config": {"autoadvance": "next"},
            "playbackType": "linear",
        },
    }
    metadata: dict = {
        "media": {
            "duration": total_duration,
            "fileSize": total_file_size,
            "readableFileSize": round(total_file_size / 1024 / 1024, 1),
        }
    }
    if payload.description:
        metadata["description"] = payload.description
    if payload.cover_image_url:
        metadata["cover"] = {"imageL": payload.cover_image_url}
    body["metadata"] = metadata
    return body


def _validate_media_url(url: str, allowed: tuple[str, ...]) -> tuple[str, str]:
    import ipaddress
    import socket
    from urllib.parse import urlsplit

    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or parsed.username
            or parsed.password
            or parsed.port not in (None, 443)
            or not any(
                host == suffix or host.endswith("." + suffix) for suffix in allowed
            )
        ):
            raise ValueError
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        if not addresses or any(
            not ipaddress.ip_address(a[4][0]).is_global for a in addresses
        ):
            raise ValueError
        return str(httpx.URL(url).copy_with(host=addresses[0][4][0])), host
    except (ValueError, OSError) as exc:
        raise UploadError("Untrusted media destination") from exc


def _download_image(url: str) -> tuple[str, bytes]:
    """Fetch bounded artwork without provider credentials and verify its dimensions."""
    import json
    import subprocess
    import tempfile

    destination, host = _validate_media_url(url, ("scdn.co",))
    try:
        with (
            httpx.Client(
                trust_env=False, follow_redirects=False, timeout=30.0
            ) as client,
            client.stream(
                "GET",
                destination,
                headers={"Host": host},
                extensions={"sni_hostname": host},
            ) as response,
        ):
            if response.status_code != 200:
                raise UploadError("Artwork download failed")
            mime = response.headers.get("content-type", "").split(";", 1)[0].lower()
            if mime not in ("image/jpeg", "image/png", "image/webp"):
                raise UploadError("Unsupported artwork type")
            content = bytearray()
            for chunk in response.iter_bytes():
                content.extend(chunk)
                if len(content) > 5 * 1024 * 1024:
                    raise UploadError("Artwork exceeds size limit")
        with tempfile.NamedTemporaryFile() as f:
            f.write(content)
            f.flush()
            codec = {"image/jpeg": "mjpeg", "image/png": "png", "image/webp": "webp"}[
                mime
            ]
            demuxer = {
                "image/jpeg": "mjpeg",
                "image/png": "png_pipe",
                "image/webp": "webp_pipe",
            }[mime]
            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-f",
                    demuxer,
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=codec_name,width,height",
                    "-of",
                    "json",
                    f.name,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=20,
                check=True,
            )
            info = json.loads(probe.stdout)["streams"][0]
            if info["codec_name"] != codec or not (
                1 <= info["width"] <= 8192 and 1 <= info["height"] <= 8192
            ):
                raise ValueError
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-protocol_whitelist",
                    "file,pipe",
                    "-f",
                    demuxer,
                    "-c:v",
                    codec,
                    "-i",
                    f.name,
                    "-frames:v",
                    "1",
                    "-f",
                    "null",
                    "-",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=20,
                check=True,
            )
        return mime, bytes(content)
    except (
        httpx.HTTPError,
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        IndexError,
    ) as exc:
        raise UploadError("Invalid artwork") from exc
