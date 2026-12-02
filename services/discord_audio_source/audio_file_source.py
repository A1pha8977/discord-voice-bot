"""Play a local audio file through FFmpeg as a Discord audio source."""

import logging
from collections.abc import Callable
from pathlib import Path

from discord import AudioSource, FFmpegPCMAudio

_logger = logging.getLogger(__name__)


class AudioFileSource(AudioSource):
    """Decode a local audio file into Discord's PCM frame format.

    FFmpeg is started on the first read rather than at construction, so a source
    waiting in the playback queue holds no process and no input thread. FFmpeg
    probes the file, so any container and codec it can read is accepted; the
    output is always 48 kHz stereo signed 16-bit PCM.

    Read from a single worker thread: the lazy start is not locked, so
    concurrent reads could start FFmpeg twice.

    ``cleanup()`` releases FFmpeg and then runs the optional ``on_cleanup``
    hook. The source never deletes the file it plays; pass a hook to remove a
    downloaded file once its playback is over.
    """

    def __init__(
        self,
        file_path: str | Path,
        *,
        on_cleanup: Callable[[], None] | None = None,
    ) -> None:
        """Bind the source to ``file_path`` without starting FFmpeg.

        Args:
            file_path: Path of the audio file to decode.
            on_cleanup: Called once, after FFmpeg is released, for example to
                delete a downloaded file.

        Raises:
            ValueError: ``file_path`` is not an existing file.
        """
        path = Path(file_path)
        self._path = path
        self._on_cleanup = on_cleanup
        self._ffmpeg_pcm: FFmpegPCMAudio | None = None
        self._closed = False
        if not path.is_file():
            raise ValueError(f"audio file does not exist: {path}")

    def read(self) -> bytes:
        """Return one PCM frame, starting FFmpeg on the first call.

        Returns:
            The next 20 ms frame as 48 kHz stereo signed 16-bit PCM, or empty
            bytes once the file is exhausted or after ``cleanup()``.

        Raises:
            discord.ClientException: FFmpeg could not be started.
        """
        if self._closed:
            return b""
        audio = self._ffmpeg_pcm
        if audio is None:
            audio = self._ffmpeg_pcm = FFmpegPCMAudio(str(self._path))
        return audio.read()

    def cleanup(self) -> None:
        """Idempotently release FFmpeg and run the cleanup hook."""
        self._closed = True
        audio = self._ffmpeg_pcm
        self._ffmpeg_pcm = None
        if audio is not None:
            audio.cleanup()
        hook = self._on_cleanup
        self._on_cleanup = None
        if hook is not None:
            try:
                hook()
            except Exception:
                _logger.exception("Audio file cleanup hook failed: path=%s", self._path)
