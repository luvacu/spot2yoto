"""Bounded, isolated downloader and verified local audio cache."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from spot2yoto.exceptions import DownloadError
from spot2yoto.youtube import VIDEO_ID, watch_url

MAX_TRACK_BYTES = 200 * 1024 * 1024
RECIPE = "mp3-v1"
_OUTPUT_LIMIT = 1024 * 1024
_STDERR_TAIL = 8192
_MIN_DURATION_TOLERANCE_SECONDS = 30
_MEDIA_ERRORS = (
    ("sign_in_required", ("confirm you’re not a bot", "confirm you're not a bot")),
    ("age_restricted", ("confirm your age", "age-restricted")),
    (
        "video_unavailable",
        ("video unavailable", "private video", "not available in your country"),
    ),
    (
        "format_unavailable",
        ("requested format is not available", "no video formats found"),
    ),
    (
        "javascript_unavailable",
        ("no supported javascript runtime", "javascript runtime not found"),
    ),
    (
        "invalid_stream",
        ("invalid data found when processing input", "error while decoding"),
    ),
    (
        "network_error",
        (
            "connection refused",
            "connection reset",
            "unable to resolve",
            "name or service not known",
            "temporary failure in name resolution",
            "certificate verify failed",
            "timed out",
        ),
    ),
)


def audio_recipe(youtube_override_id: str | None, approved_duration_ms=None) -> str:
    recipe = f"{RECIPE}:{youtube_override_id}" if youtube_override_id else RECIPE
    return (
        f"{recipe}:duration:{approved_duration_ms}" if approved_duration_ms else recipe
    )


def duration_tolerance_seconds(expected_ms: int) -> float:
    return max(_MIN_DURATION_TOLERANCE_SECONDS, expected_ms / 10_000)


def duration_matches(duration, expected_ms, approved_duration_ms=None):
    return any(
        abs(duration - expected / 1000) <= duration_tolerance_seconds(expected)
        for expected in (expected_ms, approved_duration_ms)
        if expected
    )


def _process_error(tool, exit_code, stderr):
    # Stderr may contain signed URLs, headers, or local paths. Match only known messages.
    diagnostic = stderr.decode(errors="replace").lower()
    http_error = re.search(r"\bhttp error ([45]\d{2})\b", diagnostic)
    detail = next(
        (
            code
            for code, markers in _MEDIA_ERRORS
            if any(m in diagnostic for m in markers)
        ),
        "http_error" if http_error else "process_failed",
    )
    return DownloadError.media_failure(
        detail,
        tool=tool,
        exit_code=exit_code,
        http_status=int(http_error[1]) if http_error else None,
    )


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _run(
    args: list[str], timeout: int, stop_requested=None
) -> subprocess.CompletedProcess:
    tool = args[0]
    try:
        process = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={
                "PATH": f"{Path(sys.executable).parent}:/usr/local/bin:/usr/bin:/bin",
                "HOME": "/tmp",
                "LANG": "C.UTF-8",
            },
            start_new_session=True,
        )
    except OSError as exc:
        raise DownloadError.media_failure("process_unavailable", tool=tool) from exc

    def kill_group():
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    with process:
        chunks = bytearray()
        errors = bytearray()

        def drain_stdout():
            for chunk in iter(lambda: process.stdout.read(65536), b""):
                chunks.extend(chunk)
                if len(chunks) > _OUTPUT_LIMIT:
                    kill_group()
                    return

        def drain_stderr():
            for chunk in iter(lambda: process.stderr.read(4096), b""):
                errors.extend(chunk)
                del errors[:-_STDERR_TAIL]

        readers = [
            threading.Thread(target=drain, daemon=True)
            for drain in (drain_stdout, drain_stderr)
        ]
        for reader in readers:
            reader.start()
        deadline = time.monotonic() + timeout
        stopped = None
        while process.poll() is None or any(reader.is_alive() for reader in readers):
            if stop_requested and stop_requested():
                stopped = "interrupted"
            elif time.monotonic() >= deadline:
                stopped = "timed_out"
            if stopped:
                kill_group()
                process.wait()
                break
            interval = min(0.5, max(0.01, deadline - time.monotonic()))
            if process.returncode is not None:
                for reader in readers:
                    reader.join(timeout=interval)
            else:
                try:
                    process.wait(timeout=interval)
                except subprocess.TimeoutExpired:
                    pass
        for reader in readers:
            reader.join()
        if stopped:
            raise DownloadError.media_failure(stopped, tool=tool)
        if len(chunks) > _OUTPUT_LIMIT:
            raise DownloadError.media_failure("output_limit", tool=tool)
        if process.returncode:
            raise _process_error(tool, process.returncode, errors)
        return subprocess.CompletedProcess(args, process.returncode, bytes(chunks))


def _validate(
    path: Path,
    duration_ms: int | None,
    max_bytes: int,
    stop_requested=None,
    *,
    approved_duration_ms=None,
) -> dict:
    try:
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size <= 0
            or info.st_size > max_bytes
        ):
            raise DownloadError.media_failure("invalid_file")
        probe = _run(
            [
                "ffprobe",
                "-v",
                "error",
                "-protocol_whitelist",
                "file,pipe",
                "-f",
                "mp3",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_type:format=duration",
                "-of",
                "json",
                str(path),
            ],
            30,
            stop_requested,
        )
        data = json.loads(probe.stdout)
        duration = float(data["format"]["duration"])
        if not data.get("streams") or not math.isfinite(duration) or duration <= 0:
            raise DownloadError.media_failure("invalid_stream")
        if duration_ms:
            expected = duration_ms / 1000
            tolerance = duration_tolerance_seconds(duration_ms)
            if not duration_matches(duration, duration_ms, approved_duration_ms):
                raise DownloadError.media_failure(
                    "duration_mismatch",
                    duration_check={
                        "spotify_seconds": expected,
                        "downloaded_seconds": duration,
                        "tolerance_seconds": tolerance,
                    },
                )
        _run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-protocol_whitelist",
                "file,pipe",
                "-f",
                "mp3",
                "-c:a",
                "mp3",
                "-i",
                str(path),
                "-f",
                "null",
                "-",
            ],
            120,
            stop_requested,
        )
        return {
            "recipe": RECIPE,
            "size": info.st_size,
            "sha256": _digest(path),
            "duration": duration,
        }
    except FileNotFoundError as exc:
        raise DownloadError.media_failure("no_audio_file") from exc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DownloadError.media_failure("invalid_audio") from exc


def download_track(
    track_name: str,
    artist: str,
    output_dir: Path,
    audio_format: str = "mp3",
    track_id: str | None = None,
    duration_ms: int | None = None,
    max_bytes: int = MAX_TRACK_BYTES,
    cache_max_bytes: int = 2 * 1024**3,
    stop_requested=None,
    *,
    youtube_video_id: str | None = None,
    on_youtube_match=None,
    approved_duration_ms: int | None = None,
) -> Path:
    if (
        not track_id
        or not re.fullmatch(r"[A-Za-z0-9]{1,64}", track_id)
        or audio_format != "mp3"
        or (youtube_video_id is not None and not VIDEO_ID.fullmatch(youtube_video_id))
        or (approved_duration_ms is not None and youtube_video_id is None)
    ):
        raise DownloadError.media_failure("invalid_track")
    output_dir = Path(output_dir)
    if output_dir.is_symlink():
        raise DownloadError.media_failure("invalid_cache")
    output_dir.mkdir(parents=True, exist_ok=True)
    if output_dir.is_symlink():
        raise DownloadError.media_failure("invalid_cache")
    target = output_dir / f"{track_id}.mp3"
    metadata = output_dir / f"{track_id}.json"
    try:
        if (
            not target.is_symlink()
            and not metadata.is_symlink()
            and target.is_file()
            and metadata.is_file()
            and metadata.stat().st_size <= 4096
        ):
            saved = json.loads(metadata.read_text())
            if isinstance(saved, dict):
                cached_video_id = saved.get("youtube_video_id")
                if youtube_video_id is None or cached_video_id == youtube_video_id:
                    actual = _validate(
                        target,
                        duration_ms,
                        max_bytes,
                        stop_requested,
                        approved_duration_ms=approved_duration_ms,
                    )
                    if all(
                        saved.get(k) == actual[k] for k in ("recipe", "size", "sha256")
                    ):
                        if (
                            on_youtube_match
                            and isinstance(cached_video_id, str)
                            and VIDEO_ID.fullmatch(cached_video_id)
                        ):
                            on_youtube_match(cached_video_id)
                        os.utime(target, None, follow_symlinks=False)
                        return target
    except (OSError, ValueError, DownloadError):
        pass
    if shutil.disk_usage(output_dir).free < max_bytes:
        raise DownloadError.media_failure("disk_space")
    with tempfile.TemporaryDirectory(prefix="download-", dir=output_dir) as tmp:
        work = Path(tmp)
        expected = work / "audio.mp3"
        process = _run(
            [
                "yt-dlp",
                "--ignore-config",
                "--no-plugin-dirs",
                "--no-remote-components",
                "--no-playlist",
                "--max-filesize",
                str(max_bytes),
                "--quiet",
                "--no-simulate",
                "--print",
                "after_move:%(id)s",
                "-x",
                "--audio-format",
                "mp3",
                "-o",
                str(work / "audio.%(ext)s"),
                watch_url(youtube_video_id)
                if youtube_video_id
                else f"ytsearch1:{artist} - {track_name}",
            ],
            300,
            stop_requested,
        )
        matched_video_id = process.stdout.decode(errors="replace").strip()
        if not VIDEO_ID.fullmatch(matched_video_id) or (
            youtube_video_id is not None and matched_video_id != youtube_video_id
        ):
            raise DownloadError.media_failure("video_unavailable", tool="yt-dlp")
        if on_youtube_match:
            on_youtube_match(matched_video_id)
        try:
            info = _validate(
                expected,
                duration_ms,
                max_bytes,
                stop_requested,
                approved_duration_ms=approved_duration_ms,
            )
        except DownloadError as exc:
            exc.youtube_video_id = matched_video_id
            raise
        info["youtube_video_id"] = matched_video_id
        meta_tmp = work / "metadata.json"
        meta_tmp.write_text(json.dumps(info))
        os.replace(expected, target)
        os.replace(meta_tmp, metadata)
    files = [
        p
        for p in output_dir.glob("*.mp3")
        if p != target and p.is_file() and not p.is_symlink()
    ]
    total = target.stat().st_size + sum(p.stat().st_size for p in files)
    for old in sorted(files, key=lambda p: p.stat().st_mtime):
        if total <= cache_max_bytes:
            break
        total -= old.stat().st_size
        old.unlink(missing_ok=True)
        old.with_suffix(".json").unlink(missing_ok=True)
    return target


def clean_abandoned(output_dir: Path, now: float | None = None) -> None:
    """Remove old isolated staging directories while the caller owns the sync lock."""
    cutoff = (time.time() if now is None else now) - 24 * 3600
    directory = Path(output_dir)
    if not directory.exists() or directory.is_symlink():
        return
    for path in directory.glob("download-*"):
        try:
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode) and info.st_mtime < cutoff:
                shutil.rmtree(path)
        except FileNotFoundError:
            continue
