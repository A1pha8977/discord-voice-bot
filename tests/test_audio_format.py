"""Tests for the audio format model and the components that describe audio."""

import asyncio
import unittest
from typing import Any, cast
from unittest.mock import patch

from services.discord_audio_source.audio_reader_source import PCMAudioReaderSource
from services.tts.deepseek_tts_client import DeepseekTTSConfig
from services.tts.fish_audio_tts_client import FishAudioTTSConfig
from utils.audio.audio_format import (
    AudioCodec,
    AudioContainer,
    AudioFormat,
    PCMSampleFormat,
)
from utils.audio.audio_reader import AudioReader
from utils.audio.errors import AudioFormatError


def _raw_pcm() -> AudioFormat:
    return AudioFormat(
        codec=AudioCodec.PCM,
        container=AudioContainer.NONE,
        sample_rate=24000,
        channels=1,
        sample_format=PCMSampleFormat.S16LE,
    )


class PCMSampleFormatTests(unittest.TestCase):
    def test_matches_the_ffmpeg_pcm_sample_widths(self) -> None:
        expected = {
            "u8": 1,
            "s8": 1,
            "alaw": 1,
            "mulaw": 1,
            "s16le": 2,
            "s16be": 2,
            "u16le": 2,
            "u16be": 2,
            "s24le": 3,
            "s24be": 3,
            "u24le": 3,
            "u24be": 3,
            "s32le": 4,
            "s32be": 4,
            "u32le": 4,
            "u32be": 4,
            "f32le": 4,
            "f32be": 4,
            "f64le": 8,
            "f64be": 8,
        }

        actual = {member.value: member.sample_width for member in PCMSampleFormat}

        self.assertEqual(actual, expected)

    def test_describes_other_pcm_sample_formats(self) -> None:
        for sample_format, width in (
            (PCMSampleFormat.U8, 1),
            (PCMSampleFormat.S16BE, 2),
            (PCMSampleFormat.S24LE, 3),
            (PCMSampleFormat.F32LE, 4),
            (PCMSampleFormat.F64BE, 8),
        ):
            with self.subTest(sample_format=sample_format):
                audio_format = AudioFormat(
                    codec=AudioCodec.PCM,
                    container=AudioContainer.NONE,
                    sample_rate=48000,
                    channels=2,
                    sample_format=sample_format,
                )

                self.assertEqual(audio_format.sample_width, width)

    def test_describes_containerized_pcm_with_any_sample_format(self) -> None:
        audio_format = AudioFormat(
            codec=AudioCodec.PCM,
            container=AudioContainer.WAV,
            sample_format=PCMSampleFormat.F32LE,
        )

        self.assertEqual(audio_format.sample_width, 4)


class AudioFormatTests(unittest.TestCase):
    def test_describes_raw_pcm(self) -> None:
        audio_format = _raw_pcm()

        self.assertEqual(audio_format.codec, AudioCodec.PCM)
        self.assertEqual(audio_format.container, AudioContainer.NONE)
        self.assertEqual(audio_format.sample_format, PCMSampleFormat.S16LE)
        self.assertEqual(audio_format.sample_width, 2)

    def test_describes_wav_pcm_without_rate_and_channels(self) -> None:
        audio_format = AudioFormat(
            codec=AudioCodec.PCM,
            container=AudioContainer.WAV,
            sample_format=PCMSampleFormat.S16LE,
        )

        self.assertEqual(audio_format.sample_width, 2)
        self.assertIsNone(audio_format.sample_rate)
        self.assertIsNone(audio_format.channels)

    def test_describes_mp3(self) -> None:
        audio_format = AudioFormat(
            codec=AudioCodec.MP3,
            container=AudioContainer.NONE,
            sample_rate=44100,
            channels=1,
        )

        self.assertIsNone(audio_format.sample_format)
        self.assertIsNone(audio_format.sample_width)

    def test_describes_ogg_encapsulated_opus(self) -> None:
        audio_format = AudioFormat(codec=AudioCodec.OPUS, container=AudioContainer.OGG)

        self.assertIsNone(audio_format.sample_width)

    def test_describes_raw_opus_packets(self) -> None:
        audio_format = AudioFormat(codec=AudioCodec.OPUS, container=AudioContainer.NONE)

        self.assertIsNone(audio_format.sample_width)

    def test_rejects_pcm_without_sample_format(self) -> None:
        with self.assertRaises(AudioFormatError):
            AudioFormat(
                codec=AudioCodec.PCM,
                container=AudioContainer.NONE,
                sample_rate=24000,
                channels=1,
            )

    def test_rejects_raw_pcm_without_sample_rate(self) -> None:
        with self.assertRaises(AudioFormatError):
            AudioFormat(
                codec=AudioCodec.PCM,
                container=AudioContainer.NONE,
                channels=1,
                sample_format=PCMSampleFormat.S16LE,
            )

    def test_rejects_raw_pcm_without_channels(self) -> None:
        with self.assertRaises(AudioFormatError):
            AudioFormat(
                codec=AudioCodec.PCM,
                container=AudioContainer.NONE,
                sample_rate=24000,
                sample_format=PCMSampleFormat.S16LE,
            )

    def test_rejects_nonpositive_rate_or_channels(self) -> None:
        for field in ("sample_rate", "channels"):
            for value in (0, -1):
                with self.subTest(field=field, value=value):
                    arguments = {"sample_rate": 24000, "channels": 1, field: value}
                    with self.assertRaises(AudioFormatError):
                        AudioFormat(
                            codec=AudioCodec.PCM,
                            container=AudioContainer.NONE,
                            sample_format=PCMSampleFormat.S16LE,
                            **arguments,
                        )

    def test_rejects_booleans_as_numbers(self) -> None:
        for field in ("sample_rate", "channels"):
            with self.subTest(field=field):
                arguments = {"sample_rate": 24000, "channels": 1}
                arguments[field] = cast(Any, True)
                with self.assertRaises(AudioFormatError):
                    AudioFormat(
                        codec=AudioCodec.PCM,
                        container=AudioContainer.NONE,
                        sample_format=PCMSampleFormat.S16LE,
                        **arguments,
                    )

    def test_rejects_fields_of_the_wrong_type(self) -> None:
        with self.subTest(field="codec"):
            with self.assertRaises(AudioFormatError):
                AudioFormat(codec=cast(Any, "pcm"), container=AudioContainer.NONE)
        with self.subTest(field="container"):
            with self.assertRaises(AudioFormatError):
                AudioFormat(codec=AudioCodec.MP3, container=cast(Any, "none"))
        with self.subTest(field="sample_format"):
            with self.assertRaises(AudioFormatError):
                AudioFormat(
                    codec=AudioCodec.PCM,
                    container=AudioContainer.NONE,
                    sample_rate=24000,
                    channels=1,
                    sample_format=cast(Any, "s16le"),
                )

    def test_rejects_unsupported_codec_and_container(self) -> None:
        combinations = [
            (AudioCodec.PCM, AudioContainer.OGG),
            (AudioCodec.MP3, AudioContainer.WAV),
            (AudioCodec.MP3, AudioContainer.OGG),
            (AudioCodec.OPUS, AudioContainer.WAV),
        ]
        for codec, container in combinations:
            with self.subTest(codec=codec, container=container):
                with self.assertRaises(AudioFormatError):
                    AudioFormat(codec=codec, container=container)

    def test_rejects_sample_format_on_compressed_audio(self) -> None:
        for codec, container in (
            (AudioCodec.MP3, AudioContainer.NONE),
            (AudioCodec.OPUS, AudioContainer.OGG),
        ):
            with self.subTest(codec=codec):
                with self.assertRaises(AudioFormatError):
                    AudioFormat(
                        codec=codec,
                        container=container,
                        sample_format=PCMSampleFormat.S16LE,
                    )

    def test_is_frozen_and_hashable(self) -> None:
        audio_format = _raw_pcm()

        with self.assertRaises(AttributeError):
            audio_format.codec = AudioCodec.MP3  # type: ignore[misc]
        self.assertEqual({audio_format: "value"}[_raw_pcm()], "value")


class TTSConfigFormatTests(unittest.TestCase):
    def test_deepseek_pcm_is_raw_s16le(self) -> None:
        audio_format = DeepseekTTSConfig(
            "voice", audio_format_type="pcm"
        ).audio_format()

        self.assertEqual(
            (
                audio_format.codec,
                audio_format.container,
                audio_format.sample_format,
                audio_format.sample_rate,
                audio_format.channels,
                audio_format.sample_width,
            ),
            (AudioCodec.PCM, AudioContainer.NONE, PCMSampleFormat.S16LE, 24000, 1, 2),
        )

    def test_deepseek_rejects_opus_output(self) -> None:
        with self.assertRaises(ValueError):
            DeepseekTTSConfig("voice", audio_format_type="opus")

    def test_fish_formats(self) -> None:
        expectations = {
            "pcm": (AudioCodec.PCM, AudioContainer.NONE, PCMSampleFormat.S16LE),
            "wav": (AudioCodec.PCM, AudioContainer.WAV, PCMSampleFormat.S16LE),
            "mp3": (AudioCodec.MP3, AudioContainer.NONE, None),
            "opus": (AudioCodec.OPUS, AudioContainer.OGG, None),
        }
        for name, expected in expectations.items():
            with self.subTest(format=name):
                audio_format = FishAudioTTSConfig(
                    "voice", model="s1", format=name
                ).audio_format()

                self.assertEqual(
                    (
                        audio_format.codec,
                        audio_format.container,
                        audio_format.sample_format,
                    ),
                    expected,
                )
                self.assertEqual(audio_format.channels, 1)

    def test_fish_keeps_a_requested_sample_rate(self) -> None:
        audio_format = FishAudioTTSConfig(
            "voice", model="s1", format="pcm", sample_rate=16000
        ).audio_format()

        self.assertEqual(audio_format.sample_rate, 16000)


class _FakeReader(AudioReader):
    def __init__(self, audio_format: AudioFormat) -> None:
        self._audio_format = audio_format
        self.close_count = 0

    def format(self) -> AudioFormat:
        return self._audio_format

    def unread_size(self) -> int:
        return 0

    async def read(self, max_size: int | None = None) -> bytes:
        return b""

    async def at_eof(self) -> bool:
        return True

    async def read_close(self) -> None:
        self.close_count += 1


class AudioReaderSourceFormatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        patcher = patch(
            "services.discord_audio_source.audio_reader_source.FFmpegPCMAudio"
        )
        self.ffmpeg = patcher.start()
        self.ffmpeg.return_value.read.return_value = b""
        self.addCleanup(patcher.stop)

    async def _wait_for_close(self, reader: _FakeReader) -> None:
        for _ in range(100):
            if reader.close_count:
                return
            await asyncio.sleep(0.01)

    async def _read_once(self, source: PCMAudioReaderSource) -> bytes:
        return await asyncio.to_thread(source.read)

    async def test_starts_ffmpeg_only_on_the_first_read(self) -> None:
        reader = _FakeReader(_raw_pcm())

        source = PCMAudioReaderSource(reader)
        self.ffmpeg.assert_not_called()

        await self._read_once(source)
        self.ffmpeg.assert_called_once()
        await self._read_once(source)
        self.ffmpeg.assert_called_once()
        source.cleanup()
        await self._wait_for_close(reader)

    async def test_does_not_start_ffmpeg_after_cleanup(self) -> None:
        reader = _FakeReader(_raw_pcm())

        source = PCMAudioReaderSource(reader)
        source.cleanup()
        await self._wait_for_close(reader)

        self.assertEqual(await self._read_once(source), b"")
        self.ffmpeg.assert_not_called()

    async def test_read_on_the_construction_thread_starts_nothing(self) -> None:
        reader = _FakeReader(_raw_pcm())

        source = PCMAudioReaderSource(reader)

        with self.assertRaises(RuntimeError):
            source.read()
        self.ffmpeg.assert_not_called()
        source.cleanup()
        await self._wait_for_close(reader)

    async def test_accepts_raw_s16le_pcm(self) -> None:
        reader = _FakeReader(_raw_pcm())

        source = PCMAudioReaderSource(reader)
        await self._read_once(source)

        before_options = self.ffmpeg.call_args.kwargs["before_options"]
        self.assertIn("-f s16le", before_options)
        self.assertIn("-ar 24000", before_options)
        self.assertIn("-ac 1", before_options)
        source.cleanup()
        await self._wait_for_close(reader)
        self.assertEqual(reader.close_count, 1)

    async def test_accepts_other_pcm_sample_formats(self) -> None:
        formats = [
            (PCMSampleFormat.U8, 8000, 1),
            (PCMSampleFormat.S16BE, 22050, 2),
            (PCMSampleFormat.S24LE, 44100, 2),
            (PCMSampleFormat.F32LE, 48000, 2),
            (PCMSampleFormat.ALAW, 8000, 1),
        ]

        for sample_format, sample_rate, channels in formats:
            with self.subTest(sample_format=sample_format):
                reader = _FakeReader(
                    AudioFormat(
                        codec=AudioCodec.PCM,
                        container=AudioContainer.NONE,
                        sample_rate=sample_rate,
                        channels=channels,
                        sample_format=sample_format,
                    )
                )

                source = PCMAudioReaderSource(reader)
                await self._read_once(source)

                before_options = self.ffmpeg.call_args.kwargs["before_options"]
                self.assertIn(f"-f {sample_format.value}", before_options)
                self.assertIn(f"-ar {sample_rate}", before_options)
                self.assertIn(f"-ac {channels}", before_options)
                source.cleanup()
                await self._wait_for_close(reader)
                self.assertEqual(reader.close_count, 1)

    async def test_accepts_wav(self) -> None:
        reader = _FakeReader(
            AudioFormat(
                codec=AudioCodec.PCM,
                container=AudioContainer.WAV,
                sample_format=PCMSampleFormat.S16LE,
            )
        )

        source = PCMAudioReaderSource(reader)
        await self._read_once(source)

        before_options = self.ffmpeg.call_args.kwargs["before_options"]
        self.assertEqual(before_options, "-f wav")
        source.cleanup()
        await self._wait_for_close(reader)
        self.assertEqual(reader.close_count, 1)

    async def test_accepts_ogg_opus(self) -> None:
        reader = _FakeReader(
            AudioFormat(
                codec=AudioCodec.OPUS,
                container=AudioContainer.OGG,
                sample_rate=48000,
                channels=1,
            )
        )

        source = PCMAudioReaderSource(reader)
        await self._read_once(source)

        before_options = self.ffmpeg.call_args.kwargs["before_options"]
        self.assertEqual(before_options, "-f ogg")
        source.cleanup()
        await self._wait_for_close(reader)
        self.assertEqual(reader.close_count, 1)

    async def test_rejects_containerless_variable_length_audio(self) -> None:
        formats = [
            AudioFormat(codec=AudioCodec.MP3, container=AudioContainer.NONE),
            AudioFormat(codec=AudioCodec.OPUS, container=AudioContainer.NONE),
        ]

        for audio_format in formats:
            with self.subTest(codec=audio_format.codec):
                reader = _FakeReader(audio_format)
                with self.assertRaises(ValueError):
                    PCMAudioReaderSource(reader)
                self.ffmpeg.assert_not_called()
                self.assertEqual(reader.close_count, 0)
