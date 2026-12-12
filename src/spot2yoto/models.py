"""Pydantic data models for spot2yoto."""

from __future__ import annotations

from pydantic import BaseModel

# --- Config models ---


class DownloadConfig(BaseModel):
    format: str = "mp3"
    output_dir: str = "/cache/downloads"


class SyncConfig(BaseModel):
    max_retries: int = 3
    transcode_poll_interval: int = 2
    transcode_poll_max_attempts: int = 60


# --- Spotify data models ---


class SpotifyTrack(BaseModel):
    track_id: str
    name: str
    artist: str
    duration_ms: int
    spotify_url: str
    position: int
    album_image_url: str = ""


class SpotifyPlaylist(BaseModel):
    playlist_id: str
    name: str
    snapshot_id: str
    tracks: list[SpotifyTrack]
    cover_image_url: str = ""


# --- Yoto data models ---


class YotoCard(BaseModel):
    card_id: str
    title: str = ""
    description: str = ""


class YotoUploadUrl(BaseModel):
    upload_url: str | None = None  # None if file already exists on Yoto
    upload_id: str


class YotoTranscodeResult(BaseModel):
    upload_id: str
    transcoded_sha256: str
    duration: int = 0  # seconds
    file_size: int = 0
    channels: str = "stereo"
    format: str = ""


class YotoChapter(BaseModel):
    title: str
    transcoded_sha256: str  # used as yoto:#sha in trackUrl
    duration: int = 0  # seconds
    file_size: int = 0
    channels: str = "stereo"
    format: str
    icon_media_id: str = ""  # 16x16 display icon for Yoto player


class YotoContentPayload(BaseModel):
    card_id: str
    title: str
    chapters: list[YotoChapter]
    cover_image_url: str = ""  # Yoto media URL for cover art
    description: str = ""  # Preserve card description (contains Spotify link)
