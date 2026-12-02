"""Tests for the local file audio source."""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from services.discord_audio_source.audio_file_source import AudioFileSource

_SOURCE = "services.discord_audio_source.audio_file_source.FFmpegPCMAudio"


class AudioFileSourceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "tone.wav"
        self.path.write_bytes(b"fake audio")
        patcher = patch(_SOURCE)
        self.ffmpeg = patcher.start()
        self.addCleanup(patcher.stop)
        self.ffmpeg.return_value.read.return_value = b"frame"

    async def _read_once(self, source: AudioFileSource) -> bytes:
        return await asyncio.to_thread(source.read)

    async def test_does_not_start_ffmpeg_at_construction(self) -> None:
        AudioFileSource(self.path)

        self.ffmpeg.assert_not_called()

    async def test_starts_ffmpeg_once(self) -> None:
        source = AudioFileSource(self.path)

        self.assertEqual(await self._read_once(source), b"frame")
        self.assertEqual(await self._read_once(source), b"frame")
        self.ffmpeg.assert_called_once()
        source.cleanup()

    async def test_read_after_cleanup_returns_empty_bytes(self) -> None:
        source = AudioFileSource(self.path)
        await self._read_once(source)

        source.cleanup()

        self.assertEqual(await self._read_once(source), b"")
        self.ffmpeg.assert_called_once()

    async def test_cleanup_is_idempotent(self) -> None:
        source = AudioFileSource(self.path)
        await self._read_once(source)

        source.cleanup()
        source.cleanup()

        self.ffmpeg.return_value.cleanup.assert_called_once()

    async def test_runs_the_cleanup_hook_once(self) -> None:
        hook = Mock()
        source = AudioFileSource(self.path, on_cleanup=hook)

        source.cleanup()
        source.cleanup()

        hook.assert_called_once_with()

    async def test_logs_a_failing_cleanup_hook(self) -> None:
        source = AudioFileSource(self.path, on_cleanup=Mock(side_effect=OSError))

        with self.assertLogs(
            "services.discord_audio_source.audio_file_source", level="ERROR"
        ):
            source.cleanup()

    async def test_rejects_a_missing_file(self) -> None:
        with self.assertRaises(ValueError):
            AudioFileSource(Path(self.directory.name) / "missing.wav")
        self.ffmpeg.assert_not_called()
