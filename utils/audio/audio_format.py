"""Layout description of an audio payload: codec, container, PCM sample format.

Three independent facts describe a payload:

- ``codec``: how the samples or frames are encoded.
- ``container``: what encapsulates the encoded bytes, if anything.
- ``sample_format``: how one PCM sample is represented numerically.

Keeping them apart removes the ambiguity of a single ``type`` field, where
``opus`` could mean raw packets or Ogg-encapsulated audio. Compressed codecs
carry no ``sample_format``: the field describes the bytes in the payload, not
the layout a decoder will produce from them.
"""

from dataclasses import dataclass
from enum import Enum

from utils.audio.errors import AudioFormatError


class AudioCodec(Enum):
    """Encoding of the audio payload.

    Attributes:
        PCM: Raw interleaved samples, described further by ``sample_format``.
        MP3: MPEG-1/2 Audio Layer III frames.
        OPUS: Opus packets, with or without an Ogg container.
    """

    PCM = "pcm"
    MP3 = "mp3"
    OPUS = "opus"


class AudioContainer(Enum):
    """Outer encapsulation of the encoded payload.

    Attributes:
        NONE: The payload is the encoded data itself, not a wrapped stream.
        WAV: RIFF/WAVE container around PCM samples.
        OGG: Ogg container, as used for example to carry Opus.
    """

    NONE = "none"
    WAV = "wav"
    OGG = "ogg"


class PCMSampleFormat(Enum):
    """Numeric representation of a single PCM sample.

    The value of every member is the FFmpeg raw PCM demuxer name, so it can be
    passed unchanged as the ``-f`` input format. The members mirror the PCM
    formats FFmpeg accepts: unsigned, signed and floating-point samples in
    little-endian and big-endian order, plus the two companded 8-bit codecs.

    Attributes:
        U8: Unsigned 8-bit integer samples.
        S8: Signed 8-bit integer samples.
        ALAW: 8-bit A-law companded samples, not linear PCM.
        MULAW: 8-bit mu-law companded samples, not linear PCM.
        S16LE: Signed 16-bit integer samples, little-endian.
        S16BE: Signed 16-bit integer samples, big-endian.
        U16LE: Unsigned 16-bit integer samples, little-endian.
        U16BE: Unsigned 16-bit integer samples, big-endian.
        S24LE: Signed 24-bit integer samples, little-endian.
        S24BE: Signed 24-bit integer samples, big-endian.
        U24LE: Unsigned 24-bit integer samples, little-endian.
        U24BE: Unsigned 24-bit integer samples, big-endian.
        S32LE: Signed 32-bit integer samples, little-endian.
        S32BE: Signed 32-bit integer samples, big-endian.
        U32LE: Unsigned 32-bit integer samples, little-endian.
        U32BE: Unsigned 32-bit integer samples, big-endian.
        F32LE: 32-bit floating-point samples, little-endian.
        F32BE: 32-bit floating-point samples, big-endian.
        F64LE: 64-bit floating-point samples, little-endian.
        F64BE: 64-bit floating-point samples, big-endian.
    """

    U8 = "u8"
    S8 = "s8"
    ALAW = "alaw"
    MULAW = "mulaw"
    S16LE = "s16le"
    S16BE = "s16be"
    U16LE = "u16le"
    U16BE = "u16be"
    S24LE = "s24le"
    S24BE = "s24be"
    U24LE = "u24le"
    U24BE = "u24be"
    S32LE = "s32le"
    S32BE = "s32be"
    U32LE = "u32le"
    U32BE = "u32be"
    F32LE = "f32le"
    F32BE = "f32be"
    F64LE = "f64le"
    F64BE = "f64be"

    @property
    def sample_width(self) -> int:
        """Return the width of one sample in bytes."""
        return _SAMPLE_WIDTHS[self]


_SAMPLE_WIDTHS: dict[PCMSampleFormat, int] = {
    PCMSampleFormat.U8: 1,
    PCMSampleFormat.S8: 1,
    PCMSampleFormat.ALAW: 1,
    PCMSampleFormat.MULAW: 1,
    PCMSampleFormat.S16LE: 2,
    PCMSampleFormat.S16BE: 2,
    PCMSampleFormat.U16LE: 2,
    PCMSampleFormat.U16BE: 2,
    PCMSampleFormat.S24LE: 3,
    PCMSampleFormat.S24BE: 3,
    PCMSampleFormat.U24LE: 3,
    PCMSampleFormat.U24BE: 3,
    PCMSampleFormat.S32LE: 4,
    PCMSampleFormat.S32BE: 4,
    PCMSampleFormat.U32LE: 4,
    PCMSampleFormat.U32BE: 4,
    PCMSampleFormat.F32LE: 4,
    PCMSampleFormat.F32BE: 4,
    PCMSampleFormat.F64LE: 8,
    PCMSampleFormat.F64BE: 8,
}

_SUPPORTED_CONTAINERS: dict[AudioCodec, frozenset[AudioContainer]] = {
    AudioCodec.PCM: frozenset({AudioContainer.NONE, AudioContainer.WAV}),
    AudioCodec.MP3: frozenset({AudioContainer.NONE}),
    AudioCodec.OPUS: frozenset({AudioContainer.NONE, AudioContainer.OGG}),
}


@dataclass(frozen=True)
class AudioFormat:
    """Byte layout of an audio payload.

    Instances are frozen and hashable, so a single instance can be shared
    between the producing and consuming side of a stream and used as a mapping
    key. The constructor validates the layout and reports an invalid one with
    ``AudioFormatError``.

    ``sample_rate`` and ``channels`` are optional because a container or the
    codec may describe them. Raw PCM has neither, so it requires both.

    Attributes:
        codec: Encoding of the payload.
        container: Outer encapsulation, or ``AudioContainer.NONE``.
        sample_rate: Sample rate in Hz, for example 48000.
        channels: Number of interleaved channels, for example 2.
        sample_format: PCM sample representation, or ``None`` for compressed
            audio, which has no fixed sample representation in the payload. Its
            width is published by the derived ``sample_width`` property, so a
            layout such as 24-bit or floating-point PCM stays describable.
    """

    codec: AudioCodec
    container: AudioContainer
    sample_rate: int | None = None
    channels: int | None = None
    sample_format: PCMSampleFormat | None = None

    def __post_init__(self) -> None:
        """Validate the layout.

        Raises:
            AudioFormatError: A field is of the wrong type, a rate or channel
                count is not a positive integer, the codec and container are
                not a supported combination, PCM carries no sample format, raw
                PCM lacks its rate or channel count, or compressed audio
                carries a sample format.
        """
        if not isinstance(self.codec, AudioCodec):
            raise AudioFormatError(
                f"codec must be an AudioCodec, got {type(self.codec).__name__}"
            )
        if not isinstance(self.container, AudioContainer):
            raise AudioFormatError(
                f"container must be an AudioContainer, got {type(self.container).__name__}"
            )
        if self.sample_format is not None and not isinstance(
            self.sample_format, PCMSampleFormat
        ):
            raise AudioFormatError(
                "sample_format must be a PCMSampleFormat, "
                f"got {type(self.sample_format).__name__}"
            )
        for name, value in (
            ("sample_rate", self.sample_rate),
            ("channels", self.channels),
        ):
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise AudioFormatError(
                    f"{name} must be a positive integer, got {value!r}"
                )
        if self.container not in _SUPPORTED_CONTAINERS[self.codec]:
            raise AudioFormatError(
                f"unsupported codec and container combination: "
                f"{self.codec.value} with {self.container.value}"
            )
        if self.codec is not AudioCodec.PCM:
            if self.sample_format is not None:
                raise AudioFormatError(
                    f"{self.codec.value} audio must not carry a PCM sample format"
                )
            return
        if self.sample_format is None:
            raise AudioFormatError("PCM audio requires a sample format")
        if self.container is AudioContainer.NONE and (
            self.sample_rate is None or self.channels is None
        ):
            raise AudioFormatError("raw PCM requires a sample rate and a channel count")

    @property
    def sample_width(self) -> int | None:
        """Return the width of one sample in bytes.

        Derived from ``sample_format`` so it cannot disagree with it.

        Returns:
            The width of the declared PCM sample format, for example two bytes
            for ``S16LE``, and ``None`` when the payload has no PCM sample
            format.
        """
        if self.sample_format is None:
            return None
        return self.sample_format.sample_width
