"""Tests for Pydantic models."""

from __future__ import annotations

from spot2yoto.models import (
    SpotifyPlaylist,
    SpotifyTrack,
    YotoCard,
    YotoChapter,
    YotoContentPayload,
    YotoTranscodeResult,
    YotoUploadUrl,
)


class TestSpotifyModels:
    def test_track_creation(self):
        t = SpotifyTrack(
            track_id="abc",
            name="Test",
            artist="Art",
            duration_ms=200000,
            spotify_url="https://example.com",
            position=0,
        )
        assert t.album_image_url == ""

    def test_playlist_creation(self):
        p = SpotifyPlaylist(
            playlist_id="pl1",
            name="My List",
            snapshot_id="snap1",
            tracks=[],
        )
        assert p.cover_image_url == ""
        assert p.tracks == []


class TestYotoModels:
    def test_card_defaults(self):
        c = YotoCard(card_id="c1")
        assert c.title == ""
        assert c.description == ""

    def test_upload_url_none(self):
        u = YotoUploadUrl(upload_id="u1")
        assert u.upload_url is None

    def test_transcode_result(self):
        r = YotoTranscodeResult(upload_id="u1", transcoded_sha256="abc123")
        assert r.duration == 0
        assert r.channels == "stereo"

    def test_chapter_defaults(self):
        ch = YotoChapter(title="Ch1", transcoded_sha256="sha", format="aac")
        assert ch.icon_media_id == ""

    def test_content_payload(self):
        p = YotoContentPayload(card_id="c1", title="T", chapters=[])
        assert p.cover_image_url == ""
        assert p.description == ""
