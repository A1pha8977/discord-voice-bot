"""Download the audio track of a video for playback."""

import asyncio
import itertools
import logging
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import yt_dlp
from yt_dlp.utils import YoutubeDLError

from services.discord_audio_source.audio_file_source import AudioFileSource

_logger = logging.getLogger(__name__)

_FORMAT = "bestaudio/best"

_CHUNK_SIZE = 1024 * 1024
"""Bytes requested per HTTP range request; 1 MiB avoids CDN throttling."""

_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*m")


class BiliAudioError(RuntimeError):
    """Raised when the audio of a URL cannot be downloaded.

    The message is the one yt-dlp reported, without its color escapes and
    ``ERROR:`` prefix, so it can be shown to the user unchanged.
    """


@dataclass(frozen=True)
class BiliAudioTrack:
    """A downloaded audio track and the video it came from.

    Attributes:
        source: Source over the downloaded file. It deletes that file when it is
            cleaned up.
        title: Title of the video.
        uploader: Name of the publisher, or None when yt-dlp reported none.
        uploader_id: Identifier of the publisher, or None when it is unknown.
        video_id: Identifier of the video, for example its BV number.
        duration: Length of the video in seconds, or None when it is unknown.
        webpage_url: Page the audio was downloaded from.
    """

    source: AudioFileSource
    title: str
    uploader: str | None
    uploader_id: str | None
    video_id: str
    duration: float | None
    webpage_url: str


class BiliAudio:
    """Download the audio tracks of URLs into one temporary directory.

    yt-dlp has no asynchronous API, so the download runs on the executor of the
    running loop. Cancelling the caller does not stop a download that is already
    running: the thread finishes it, and the file it produced is deleted at once
    so a cancelled request leaves no audio behind.

    An instance owns one directory during its lifetime. The sources returned by
    ``fetch`` delete their own file once playback is over, so the directory is
    empty between playbacks, and ``cleanup`` removes it with whatever is left.
    """

    def __init__(self, cookie_file: Path | None = None) -> None:
        """Create the downloader and the directory that holds its downloads.

        Args:
            cookie_file: Netscape formatted cookie file handed to yt-dlp. It is
                read when a download starts and written back when it ends, so it
                must stay writable.

        Raises:
            ValueError: ``cookie_file`` is given but is not an existing file.
        """
        if cookie_file is not None and not cookie_file.is_file():
            raise ValueError(f"{cookie_file} is not a file")
        self._cookie_file = cookie_file
        self._sequence = itertools.count(1)
        self._directory = Path(tempfile.mkdtemp(prefix="bili-audio-"))
        _logger.info("Bilibili audio directory created: path=%s", self._directory)

    def fetch(self, url: str) -> asyncio.Future[BiliAudioTrack]:
        """Start the download of ``url`` and return the pending track.

        The returned future resolves to the track once the download finished.
        The download runs on the executor of the running loop, so the caller
        keeps running while it happens. Cancelling the future does not stop a
        download that is already running: the thread finishes it, and the file it
        produced is deleted at once so a cancelled request leaves no audio
        behind.

        Args:
            url: Page URL to take the audio track from.

        Returns:
            A future of the downloaded track. Its source deletes the file when
            it is cleaned up, so the caller must not reuse the path afterwards.

        Raises:
            BiliAudioError: yt-dlp could not download the URL, wrote no single
                audio file, or reported no video information. The future carries
                the error; this call does not raise it. Its message comes from
                yt-dlp and can be shown to the user.
        """
        return asyncio.ensure_future(self._fetch(url))

    async def _fetch(self, url: str) -> BiliAudioTrack:
        """Await the executor download and clean up after a cancelled caller."""
        future = asyncio.get_running_loop().run_in_executor(None, self._download, url)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            future.add_done_callback(self._discard_source)
            raise

    def _download(self, url: str) -> BiliAudioTrack:
        """Run the blocking download of ``url`` and return the track.

        The source of the track deletes its file when its ``cleanup()`` runs,
        which the playback item calls once the file reached a terminal state.

        Raises:
            BiliAudioError: yt-dlp could not download the URL, wrote no single
                audio file, or reported no video information.
        """
        downloaded: list[Path] = []
        metadata: list[dict[str, Any]] = []

        def record(status: dict[str, Any]) -> None:
            if status.get("status") != "finished":
                return
            path = Path(status["filename"])
            if path not in downloaded:
                downloaded.append(path)
            info = status.get("info_dict")
            if isinstance(info, dict):
                metadata.append(info)

        options: dict[str, Any] = {
            "format": _FORMAT,
            "outtmpl": str(
                self._directory / f"{next(self._sequence):05d}-%(id)s.%(ext)s"
            ),
            "noplaylist": True,
            "progress_hooks": [record],
            "http_chunk_size": _CHUNK_SIZE,
        }
        if self._cookie_file is not None:
            options["cookiefile"] = str(self._cookie_file)
        try:
            with yt_dlp.YoutubeDL(cast(Any, options)) as ydl:
                error_code = ydl.download(url)
        except YoutubeDLError as error:
            raise BiliAudioError(_error_message(error)) from error
        if error_code != 0:
            raise BiliAudioError(f"yt-dlp reported {error_code} failed download(s)")
        if len(downloaded) != 1:
            raise BiliAudioError(
                f"expected one downloaded audio file, got {downloaded}"
            )
        path = downloaded[0]
        try:
            if not path.is_file():
                raise BiliAudioError(f"downloaded audio file is missing: {path}")
            if not metadata:
                raise BiliAudioError("yt-dlp reported no video information")
            info = metadata[-1]
            title = _required_text(info, "title", url)
            video_id = _required_text(info, "id", url)
            webpage_url = _required_text(info, "webpage_url", url)
        except BiliAudioError:
            self._remove_file(path)
            raise
        _logger.info("Bilibili audio downloaded: path=%s", path.name)
        return BiliAudioTrack(
            source=AudioFileSource(path, on_cleanup=lambda: self._remove_file(path)),
            title=title,
            uploader=_optional_text(info, "uploader"),
            uploader_id=_optional_text(info, "uploader_id"),
            video_id=video_id,
            duration=_optional_float(info, "duration"),
            webpage_url=webpage_url,
        )

    def _discard_source(self, future: asyncio.Future[BiliAudioTrack]) -> None:
        """Delete the file of a download whose caller was cancelled.

        Args:
            future: Executor future of the download, kept alive by ``shield`` so
                its result is still delivered after the caller went away.
        """
        if future.cancelled():
            return
        error = future.exception()
        if error is not None:
            _logger.error("Bilibili audio download failed after cancel: %r", error)
            return
        future.result().source.cleanup()

    def _remove_file(self, path: Path) -> None:
        """Delete one downloaded file after its playback ended.

        Args:
            path: File written by the download that produced the source.
        """
        try:
            path.unlink(missing_ok=True)
        except OSError:
            _logger.exception("Failed to delete Bilibili audio: path=%s", path)

    def cleanup(self) -> None:
        """Remove the download directory with every file still in it."""
        shutil.rmtree(self._directory, ignore_errors=True)
        _logger.info("Bilibili audio directory removed: path=%s", self._directory)


def _required_text(info: dict[str, Any], key: str, url: str) -> str:
    """Return a text field of ``info`` that the track cannot do without.

    Args:
        info: Video information reported by yt-dlp.
        key: Field to read.
        url: Downloaded URL, used in the error message.

    Returns:
        The field with surrounding whitespace removed.

    Raises:
        BiliAudioError: The field is missing, empty or not a string.
    """
    value = info.get(key)
    if not isinstance(value, str) or not value.strip():
        raise BiliAudioError(f"yt-dlp reported no {key} for {url}")
    return value.strip()


def _optional_text(info: dict[str, Any], key: str) -> str | None:
    """Return a text field of ``info``, or None when it is absent.

    Args:
        info: Video information reported by yt-dlp.
        key: Field to read.

    Returns:
        The field with surrounding whitespace removed, or None when yt-dlp
        reported nothing usable for it.
    """
    value = info.get(key)
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _optional_float(info: dict[str, Any], key: str) -> float | None:
    """Return a numeric field of ``info``, or None when it is absent.

    Args:
        info: Video information reported by yt-dlp.
        key: Field to read.

    Returns:
        The field as a float, or None when yt-dlp reported nothing numeric.
    """
    value = info.get(key)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    return float(value)


def _error_message(error: BaseException) -> str:
    """Return the message of ``error`` as one line without color escapes.

    Args:
        error: Error raised by yt-dlp.

    Returns:
        The message with ANSI escapes, ``ERROR:`` prefixes and line breaks
        removed, ready to be shown to the user.
    """
    text = " ".join(_ANSI_ESCAPE.sub("", str(error)).split())
    while text.startswith("ERROR:"):
        text = text[len("ERROR:") :].strip()
    return text
