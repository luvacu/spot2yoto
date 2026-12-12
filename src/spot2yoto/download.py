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

MAX_TRACK_BYTES = 200 * 1024 * 1024
RECIPE = "mp3-v1"


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _run(
    args: list[str], timeout: int, stop_requested=None
) -> subprocess.CompletedProcess:
    try:
        process = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={
                "PATH": f"{Path(sys.executable).parent}:/usr/local/bin:/usr/bin:/bin",
                "HOME": "/tmp",
                "LANG": "C.UTF-8",
            },
            start_new_session=True,
        )
        chunks = bytearray()

        def drain():
            while True:
                chunk = process.stdout.read(65536)
                if not chunk:
                    return
                chunks.extend(chunk)
                if len(chunks) > 1024 * 1024:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    return

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        deadline = time.monotonic() + timeout
        while process.poll() is None:
            if (stop_requested and stop_requested()) or time.monotonic() >= deadline:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                reader.join()
                raise DownloadError("Media process interrupted or timed out")
            try:
                process.wait(timeout=min(0.5, max(0.01, deadline - time.monotonic())))
            except subprocess.TimeoutExpired:
                pass
        reader.join()
        output = bytes(chunks)
        if process.returncode or len(output) > 1024 * 1024:
            raise DownloadError("Media process failed")
        return subprocess.CompletedProcess(args, process.returncode, output)
    except OSError as exc:
        raise DownloadError("Media process unavailable") from exc


def _validate(
    path: Path, duration_ms: int | None, max_bytes: int, stop_requested=None
) -> dict:
    try:
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_size <= 0
            or info.st_size > max_bytes
        ):
            raise DownloadError("Invalid downloaded file")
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
            raise DownloadError("Invalid audio stream")
        if duration_ms and abs(duration - duration_ms / 1000) > max(
            15, duration_ms / 10000
        ):
            raise DownloadError("Audio duration mismatch")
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
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise DownloadError("Invalid downloaded audio") from exc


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
) -> Path:
    if (
        not track_id
        or not re.fullmatch(r"[A-Za-z0-9]{1,64}", track_id)
        or audio_format != "mp3"
    ):
        raise DownloadError("Invalid track or audio format")
    output_dir = Path(output_dir)
    if output_dir.is_symlink():
        raise DownloadError("Invalid cache directory")
    output_dir.mkdir(parents=True, exist_ok=True)
    if output_dir.is_symlink():
        raise DownloadError("Invalid cache directory")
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
            actual = _validate(target, duration_ms, max_bytes, stop_requested)
            if all(saved.get(k) == actual[k] for k in ("recipe", "size", "sha256")):
                os.utime(target, None, follow_symlinks=False)
                return target
    except (OSError, ValueError, DownloadError):
        pass
    if shutil.disk_usage(output_dir).free < max_bytes:
        raise DownloadError("Insufficient disk space")
    with tempfile.TemporaryDirectory(prefix="download-", dir=output_dir) as tmp:
        work = Path(tmp)
        expected = work / "audio.mp3"
        _run(
            [
                "yt-dlp",
                "--ignore-config",
                "--no-plugin-dirs",
                "--no-remote-components",
                "--no-playlist",
                "--max-filesize",
                str(max_bytes),
                "--quiet",
                "-x",
                "--audio-format",
                "mp3",
                "-o",
                str(work / "audio.%(ext)s"),
                f"ytsearch1:{artist} - {track_name}",
            ],
            300,
            stop_requested,
        )
        info = _validate(expected, duration_ms, max_bytes, stop_requested)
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
