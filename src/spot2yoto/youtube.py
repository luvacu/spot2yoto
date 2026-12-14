"""Validate YouTube links before using them in the browser or downloader."""

import re
from urllib.parse import parse_qs, urlsplit

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}


def video_id_from_url(value: str) -> str | None:
    value = value.strip()
    if not value.lower().startswith("https://") or re.search(r"[\\\s\x00-\x1f]", value):
        return None
    try:
        url = urlsplit(value)
        if url.username is not None or url.port not in (None, 443):
            return None
    except ValueError:
        return None
    path = url.path.split("/")
    video_id = ""
    if url.hostname == "youtu.be" and len(path) == 2:
        video_id = path[1]
    elif url.hostname in YOUTUBE_HOSTS:
        if url.path == "/watch":
            video_id = parse_qs(url.query, keep_blank_values=True).get("v", [""])[0]
        elif len(path) == 3 and path[1] in {"shorts", "live", "embed"}:
            video_id = path[2]
    elif (
        url.hostname == "www.youtube-nocookie.com"
        and len(path) == 3
        and path[1] == "embed"
    ):
        video_id = path[2]
    return video_id if VIDEO_ID.fullmatch(video_id) else None


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"
