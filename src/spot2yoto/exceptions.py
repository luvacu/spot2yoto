"""Custom exception hierarchy for spot2yoto."""


class Spot2YotoError(Exception):
    """Base exception for all spot2yoto errors."""


class ConfigError(Spot2YotoError):
    """Configuration file missing, invalid, or incomplete."""


class AuthError(Spot2YotoError):
    """Authentication failure (expired tokens, bad credentials, etc.)."""


class YotoAPIError(Spot2YotoError):
    """Yoto API returned an unexpected response."""

    def __init__(self, message: str, status_code: int | None = None):
        self.status_code = status_code
        super().__init__(message)


class SpotifyError(Spot2YotoError):
    """Spotify API or spotdl failure."""


class DownloadError(SpotifyError):
    """Audio preparation failed, optionally with a structured diagnostic."""

    def __init__(
        self,
        message,
        *,
        detail=None,
        tool=None,
        exit_code=None,
        http_status=None,
        duration_check=None,
    ):
        super().__init__(message)
        self.detail = detail
        self.tool = tool
        self.exit_code = exit_code
        self.http_status = http_status
        self.duration_check = duration_check
        self.track_title = None
        self.youtube_video_id = None

    @classmethod
    def media_failure(cls, detail, **context):
        return cls(DOWNLOAD_DETAILS[detail], detail=detail, **context)


DOWNLOAD_DETAILS = {
    "invalid_track": "The Spotify track ID or requested audio format is invalid.",
    "invalid_cache": "The audio cache directory is invalid.",
    "disk_space": "The audio cache drive has insufficient free space.",
    "filesystem_error": "The worker could not read or write the audio cache.",
    "process_unavailable": "The worker could not start the media tool.",
    "interrupted": "Audio preparation was interrupted.",
    "timed_out": "The media tool exceeded its time limit.",
    "output_limit": "The media tool exceeded its output limit.",
    "process_failed": "The media tool exited with an error.",
    "sign_in_required": "YouTube asked the worker to sign in to confirm it wasn’t a bot.",
    "video_unavailable": "YouTube reported that the selected video is unavailable or private.",
    "age_restricted": "YouTube reported an age restriction on the selected video.",
    "format_unavailable": "yt-dlp could not find a usable audio format.",
    "javascript_unavailable": "yt-dlp reported that a supported JavaScript runtime is unavailable.",
    "network_error": "The media tool reported a network or DNS failure.",
    "http_error": "The media source returned an HTTP error.",
    "no_audio_file": "yt-dlp did not produce the expected MP3 file.",
    "invalid_file": "The downloaded audio file is empty, oversized, or invalid.",
    "invalid_stream": "The downloaded file has no valid audio stream.",
    "duration_mismatch": "The downloaded audio duration differs from the Spotify track duration.",
    "invalid_audio": "The worker could not inspect the downloaded audio.",
}


class UploadError(YotoAPIError):
    """Failed to upload audio to Yoto."""


class TranscodeError(YotoAPIError):
    """Yoto transcode polling timed out or failed."""


class SyncError(Spot2YotoError):
    """Error during sync orchestration."""


def provider_error_code(status, fallback):
    return {
        401: "auth_required",
        403: "permission_denied",
        429: "rate_limited",
    }.get(status, fallback)
