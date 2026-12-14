"""Tests for Yoto API client."""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from spot2yoto.exceptions import TranscodeError, YotoAPIError
from spot2yoto.models import (
    YotoChapter,
    YotoContentPayload,
)
from spot2yoto.yoto_client import (
    YotoClient,
    _audio_content_type,
    _build_content_body,
    file_sha256,
)


class TestFileSha256:
    def test_correct_hash(self, mp3_file: Path):
        expected = hashlib.sha256(mp3_file.read_bytes()).hexdigest()
        assert file_sha256(mp3_file) == expected

    def test_empty_file(self, tmp_path: Path):
        f = tmp_path / "empty"
        f.write_bytes(b"")
        expected = hashlib.sha256(b"").hexdigest()
        assert file_sha256(f) == expected


@pytest.mark.parametrize(
    ("digest", "valid"),
    [
        ("-_Ab" * 10 + "cdE", True),
        ("a" * 64, True),
        ("a" * 42, False),
        ("a" * 42 + "/", False),
    ],
)
def test_poll_transcode_preserves_yoto_digest(digest, valid):
    response = httpx.Response(
        200,
        json={
            "transcode": {
                "transcodedSha256": digest,
                "transcodedInfo": {
                    "duration": 79,
                    "fileSize": 736_198,
                    "channels": "mono",
                    "format": "opus",
                },
            }
        },
    )
    with (
        YotoClient(lambda _: "fixture") as client,
        patch.object(client._client, "get", return_value=response),
    ):
        if valid:
            result = client.poll_transcode("upload", interval=0, max_attempts=1)
            assert result.transcoded_sha256 == digest
        else:
            with pytest.raises(TranscodeError, match="Invalid transcode metadata"):
                client.poll_transcode("upload", interval=0, max_attempts=1)


class TestBuildContentBody:
    def test_basic(self):
        payload = YotoContentPayload(
            card_id="c1",
            title="My Card",
            chapters=[
                YotoChapter(
                    title="Ch1",
                    transcoded_sha256="sha1",
                    duration=60,
                    file_size=1_048_576,
                    format="aac",
                ),
            ],
        )
        body = _build_content_body(payload)
        assert body["title"] == "My Card"
        assert len(body["content"]["chapters"]) == 1
        ch = body["content"]["chapters"][0]
        assert ch["key"] == "01"
        assert ch["title"] == "Ch1"
        assert ch["tracks"][0]["trackUrl"] == "yoto:#sha1"
        assert ch["tracks"][0]["format"] == "aac"
        assert ch["fileSize"] == 1_048_576
        assert body["content"]["playbackType"] == "linear"
        assert body["content"]["config"]["autoadvance"] == "next"
        assert body["metadata"]["media"] == {
            "duration": 60,
            "fileSize": 1_048_576,
            "readableFileSize": 1.0,
        }

    def test_multiple_chapters(self):
        chapters = [
            YotoChapter(title=f"Ch{i}", transcoded_sha256=f"sha{i}", format="aac")
            for i in range(3)
        ]
        payload = YotoContentPayload(card_id="c1", title="T", chapters=chapters)
        body = _build_content_body(payload)
        keys = [ch["key"] for ch in body["content"]["chapters"]]
        assert keys == ["01", "02", "03"]

    def test_with_cover_and_description(self):
        payload = YotoContentPayload(
            card_id="c1",
            title="T",
            chapters=[YotoChapter(title="Ch", transcoded_sha256="s", format="aac")],
            cover_image_url="https://img.com/cover.jpg",
            description="My playlist desc",
        )
        body = _build_content_body(payload)
        assert body["metadata"]["cover"]["imageL"] == "https://img.com/cover.jpg"
        assert body["metadata"]["description"] == "My playlist desc"

    def test_media_metadata_is_always_present(self):
        payload = YotoContentPayload(
            card_id="c1",
            title="T",
            chapters=[YotoChapter(title="Ch", transcoded_sha256="s", format="aac")],
        )
        body = _build_content_body(payload)
        assert body["metadata"]["media"]["duration"] == 0

    def test_icon_media_id(self):
        payload = YotoContentPayload(
            card_id="c1",
            title="T",
            chapters=[
                YotoChapter(
                    title="Ch",
                    transcoded_sha256="s",
                    icon_media_id="icon-123",
                    format="aac",
                ),
            ],
        )
        body = _build_content_body(payload)
        ch = body["content"]["chapters"][0]
        assert ch["display"]["icon16x16"] == "yoto:#icon-123"
        assert ch["tracks"][0]["display"]["icon16x16"] == "yoto:#icon-123"


class TestAudioContentType:
    def test_mp3(self):
        assert _audio_content_type(Path("song.mp3")) == "audio/mpeg"

    def test_m4a(self):
        assert _audio_content_type(Path("song.m4a")) in {"audio/mp4", "audio/x-m4a"}


class TestYotoClientRequest:
    def test_successful_get(self):
        client = YotoClient(lambda force: "token")
        response = httpx.Response(200, json={"cards": []})
        with patch.object(client._client, "request", return_value=response):
            assert client._get("/test") == {"cards": []}
        client.close()

    def test_errors_do_not_expose_provider_body(self):
        client = YotoClient(lambda force: "token")
        response = httpx.Response(500, text="secret value")
        with (
            patch.object(client._client, "request", return_value=response),
            pytest.raises(YotoAPIError) as error,
        ):
            client._get("/test")
        assert "secret value" not in str(error.value)
        client.close()

    def test_mutation_is_not_retried_on_rate_limit(self):
        client = YotoClient(lambda force: "token")
        response = httpx.Response(429, headers={"Retry-After": "1"})
        with patch.object(client._client, "request", return_value=response) as request:
            with pytest.raises(YotoAPIError):
                client._post("/content", json={})
            assert request.call_count == 1
        client.close()

    def test_rejects_untrusted_signed_upload(self, tmp_path):
        from spot2yoto.exceptions import UploadError

        client = YotoClient(lambda force: "token")
        with pytest.raises(UploadError):
            client.upload_file("https://127.0.0.1/upload", tmp_path / "audio.mp3")
        client.close()


def test_image_validation_decodes_bounded_png(tmp_path, monkeypatch):
    import subprocess
    from contextlib import contextmanager

    from spot2yoto import yoto_client

    image = tmp_path / "art.png"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:size=16x16",
            "-frames:v",
            "1",
            str(image),
        ],
        check=True,
    )

    class Response:
        status_code = 200

        def __init__(self):
            self.headers = {"content-type": "image/png"}

        def iter_bytes(self):
            yield image.read_bytes()

    @contextmanager
    def stream(*args, **kwargs):
        yield Response()

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def stream(self, *args, **kwargs):
            return stream()

    monkeypatch.setattr(
        yoto_client,
        "_validate_media_url",
        lambda *args: ("https://93.184.216.34/image/a", "i.scdn.co"),
    )
    monkeypatch.setattr(yoto_client.httpx, "Client", Client)
    mime, data = yoto_client._download_image("https://i.scdn.co/image/a")
    assert mime == "image/png" and data == image.read_bytes()


def test_upload_pins_public_ip_and_preserves_tls_hostname(tmp_path, monkeypatch):
    import socket

    from spot2yoto import yoto_client

    seen = {}
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **k: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))
        ],
    )

    class Client:
        def __init__(self, **kwargs):
            seen["client"] = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def put(self, url, **kwargs):
            seen["url"] = url
            seen.update(kwargs)
            return type("Response", (), {"status_code": 200})()

    client = YotoClient(lambda force: "token")
    monkeypatch.setattr(yoto_client.httpx, "Client", Client)
    path = tmp_path / "audio.mp3"
    path.write_bytes(b"audio")
    client.upload_file("https://bucket.amazonaws.com/object?signature=secret", path)
    assert seen["url"] == "https://93.184.216.34/object?signature=secret"
    assert seen["headers"]["Host"] == "bucket.amazonaws.com"
    assert seen["extensions"]["sni_hostname"] == "bucket.amazonaws.com"
    assert seen["client"]["trust_env"] is False
    client.close()
