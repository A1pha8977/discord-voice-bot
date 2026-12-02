"""Adapt an asynchronous AudioReader to a synchronous Discord audio source.

The pipe bridge is independent of TTS providers and input encoding. The source
accepts containerless fixed-width PCM, WAV and Ogg-encapsulated Opus, and always
produces 48 kHz stereo signed 16-bit PCM, so the result stays compatible with
``PCMVolumeTransformer``. Containerless variable-length audio is rejected: raw
MP3 frames and raw Opus packets need the framing that a byte stream does not
preserve.

FFmpeg is started on the first read rather than at construction, so a source
queued for later playback holds no process and no input thread.
"""

import asyncio
import io
import logging
import struct
import threading
from concurrent.futures import Future

from discord import AudioSource, FFmpegPCMAudio

from utils.audio.audio_format import AudioCodec, AudioContainer, AudioFormat
from utils.audio.audio_reader import AudioReader

_logger = logging.getLogger(__name__)


class _AudioReaderPipe(io.BufferedIOBase):
    """Bridge FFmpeg's blocking input thread to a reader's event loop.

    Each read schedules one asynchronous read on the supplied loop and blocks
    the calling thread for its result. The loop must remain running. Reader
    errors are saved in ``error`` and exposed to FFmpeg as EOF so the owning
    audio source can raise them from its playback-thread read.
    """

    def __init__(self, reader: AudioReader, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__()
        self._reader = reader
        self._loop = loop
        self._lock = threading.Lock()
        self._pending: Future[bytes] | None = None
        self._close_future: Future[None] | None = None
        self.error: Exception | None = None
        self.bytes_read = 0

    def read(self, size: int | None = -1) -> bytes:
        """Return a reader chunk, or empty bytes on closure, EOF, or failure.

        A negative or absent size uses the reader's natural chunk size rather
        than draining the entire stream. Never call this on the reader's loop
        thread: waiting for the scheduled coroutine there would deadlock.
        """
        with self._lock:
            if self.closed:
                return b""
            future = asyncio.run_coroutine_threadsafe(
                self._reader.read(None if size is None or size < 0 else size),
                self._loop,
            )
            self._pending = future
        try:
            data = future.result()
            self.bytes_read += len(data)
            return data
        except Exception as error:
            with self._lock:
                if not self.closed:
                    self.error = error
            return b""
        finally:
            with self._lock:
                self._pending = None

    def close(self) -> None:
        """Idempotently cancel a pending read and schedule reader shutdown.

        Does not wait for ``read_close()`` to finish. The reader's loop must
        still be running to execute shutdown; a closed loop cannot accept it.
        """
        with self._lock:
            if self.closed:
                return
            super().close()
            if self._pending is not None:
                self._pending.cancel()
            if not self._loop.is_closed():
                self._close_future = asyncio.run_coroutine_threadsafe(
                    self._reader.read_close(), self._loop
                )


class PCMAudioReaderSource(AudioSource):
    """Convert audio from an AudioReader into Discord's PCM frame format.

    Accepted input layouts:

    - Fixed-width PCM without a container, in any ``PCMSampleFormat`` such as
      ``S16LE``, ``S24LE`` or ``F32LE``, together with a positive sample rate
      and channel count.
    - WAV, which carries the rate, channel count and sample format in its own
      header.
    - Ogg-encapsulated Opus, whose pages carry the section boundaries.

    FFmpeg decodes and resamples every accepted layout to 48 kHz stereo signed
    16-bit PCM; each nonempty read returns a 20 ms frame (3840 bytes). This
    adapter does not pad an incomplete final frame.

    Containerless variable-length audio is rejected: raw MP3 frames and raw
    Opus packets need their original framing, which the byte-stream contract
    does not preserve.

    FFmpeg does not probe containerless input, so the reported sample format,
    rate and channel count must describe the produced bytes exactly. A wrong
    declaration is not an error FFmpeg can detect: it yields noise or a wrong
    speed instead.

    The layout is validated at construction, but FFmpeg is started on the first
    read, so a source waiting in the queue holds no process and no input thread.
    Construct on the reader's running event loop. Read from a worker thread, such
    as Discord's playback thread or a prefetch executor, while keeping the
    reader's loop running. The lazy start means a single consumer is required:
    concurrent reads could start FFmpeg twice.

    The source takes responsibility for closing the reader once its pipe has
    been created, including when the first read cannot start FFmpeg. A layout
    rejected during construction leaves the reader with the caller. Call
    ``cleanup()`` when the source is no longer needed, even if it was never
    submitted for playback.
    """

    def __init__(self, reader: AudioReader) -> None:
        """Validate the layout and prepare the deferred FFmpeg pipeline.

        Args:
            reader: Reader bound to the current event loop, yielding the audio
                described by its own ``format()``.

        Raises:
            ValueError: The layout is a containerless variable-length format, or
                containerless PCM lacks its sample format, a positive sample
                rate or a positive channel count.
            RuntimeError: There is no running event loop.
        """
        self._audio: FFmpegPCMAudio | None = None
        loop = asyncio.get_running_loop()
        self._reader_pipe = _AudioReaderPipe(reader, loop)
        self._loop_thread = threading.get_ident()
        self._stream_id = id(reader)
        self._frames = 0
        self._pcm_bytes = 0
        self._peak = 0
        self._audio_format = reader.format()
        self._input_options = _ffmpeg_input_options(self._audio_format)

    def read(self) -> bytes:
        """Block for one PCM frame, returning empty bytes when exhausted or closed.

        The first call starts FFmpeg. Reader failures captured by the pipe are
        re-raised on the calling thread.
        Raises:
            RuntimeError: The call runs on the construction thread.
            Exception: The reader or FFmpeg reports a failure while reading.
        """
        if threading.get_ident() == self._loop_thread:
            raise RuntimeError("AudioReaderSource.read() requires a playback thread")
        pipe = self._reader_pipe
        if pipe.closed:
            return b""
        if self._audio is None:
            try:
                self._audio = FFmpegPCMAudio(
                    pipe,
                    pipe=True,
                    before_options=self._input_options,
                )
            except Exception:
                self.cleanup()
                raise
            audio_format = self._audio_format
            _logger.info(
                "Audio source created: stream=%x codec=%s container=%s sample_format=%s "
                "sample_rate=%s channels=%s",
                self._stream_id,
                audio_format.codec.value,
                audio_format.container.value,
                audio_format.sample_format.value
                if audio_format.sample_format is not None
                else "none",
                audio_format.sample_rate,
                audio_format.channels,
            )
        audio = self._audio
        if audio is None:
            return b""
        data = audio.read()
        if pipe.error is not None:
            _logger.error(
                "TTS PCM read failed: stream=%x error_type=%s cause_type=%s",
                self._stream_id,
                type(pipe.error).__name__,
                type(pipe.error.__cause__).__name__,
            )
            raise pipe.error
        if data:
            self._frames += 1
            self._pcm_bytes += len(data)
            self._peak = max(
                self._peak,
                max(
                    (abs(sample) for (sample,) in struct.iter_unpack("<h", data)),
                    default=0,
                ),
            )
            if self._frames == 1:
                _logger.debug(
                    "TTS first PCM frame: stream=%x bytes=%s peak=%s",
                    self._stream_id,
                    len(data),
                    self._peak,
                )
        else:
            _logger.debug(
                "TTS PCM EOF: stream=%x input_bytes=%s frames=%s output_bytes=%s peak=%s",
                self._stream_id,
                pipe.bytes_read,
                self._frames,
                self._pcm_bytes,
                self._peak,
            )
        return data

    def is_opus(self) -> bool:
        """Return False: output is PCM and Discord must encode it to Opus."""
        return False

    def cleanup(self) -> None:
        """Idempotently close the input pipe and release the FFmpeg process.

        Reader shutdown is scheduled on its event loop, not awaited here.
        Close the source before stopping that loop so the reader can shut down.
        """
        if self._reader_pipe is not None:
            self._reader_pipe.close()
        audio = self._audio
        self._audio = None
        if audio is not None:
            _logger.debug(
                "TTS PCM cleanup: stream=%x input_bytes=%s frames=%s output_bytes=%s peak=%s",
                self._stream_id,
                self._reader_pipe.bytes_read if self._reader_pipe is not None else 0,
                self._frames,
                self._pcm_bytes,
                self._peak,
            )
            audio.cleanup()


def _ffmpeg_input_options(audio_format: AudioFormat) -> str:
    """Return the FFmpeg input options that describe ``audio_format``.

    Containerless PCM needs its sample format, rate and channel count spelled
    out, because FFmpeg cannot probe them from the bytes. A container states
    the same facts in its own header, so only its demuxer name is passed.

    Args:
        audio_format: Layout of the produced bytes.

    Returns:
        A string of FFmpeg input options, placed before the input URL.

    Raises:
        ValueError: The layout is a containerless variable-length format, or
            containerless PCM lacks its sample format, a positive sample rate
            or a positive channel count.
    """
    if (
        audio_format.codec is AudioCodec.PCM
        and audio_format.container is AudioContainer.NONE
    ):
        sample_format = audio_format.sample_format
        if sample_format is None:
            raise ValueError("containerless PCM requires a sample format")
        sample_rate = audio_format.sample_rate
        if sample_rate is None or sample_rate <= 0:
            raise ValueError("containerless PCM requires a positive sample rate")
        channels = audio_format.channels
        if channels is None or channels <= 0:
            raise ValueError("containerless PCM requires a positive channel count")
        return f"-f {sample_format.value} -ar {sample_rate} -ac {channels}"
    if (
        audio_format.codec is AudioCodec.PCM
        and audio_format.container is AudioContainer.WAV
    ):
        return "-f wav"
    if (
        audio_format.codec is AudioCodec.OPUS
        and audio_format.container is AudioContainer.OGG
    ):
        return "-f ogg"
    raise ValueError(
        "unsupported audio layout, a container is required for variable-length "
        f"audio: {audio_format.codec.value} with {audio_format.container.value}"
    )
