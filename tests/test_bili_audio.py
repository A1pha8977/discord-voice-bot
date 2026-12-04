"""Tests for the Bilibili audio downloader."""

import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from yt_dlp.utils import DownloadError

from services.bili_audio.bili_audio import BiliAudio, BiliAudioError

_VIDEO_INFO: dict[str, Any] = {
    "id": "BV1xx",
    "title": "a bilibili video",
    "uploader": "alpha",
    "uploader_id": "12345",
    "duration": 33.5,
    "webpage_url": "https://www.bilibili.com/video/BV1xx",
}


class _FakeYoutubeDL:
    downloaded: Path | None = None
    options: dict[str, Any] = {}
    info: dict[str, Any] = _VIDEO_INFO

    def __init__(self, options: dict[str, Any]) -> None:
        self._options = options
        type(self).options = options

    def __enter__(self) -> "_FakeYoutubeDL":
        return self

    def __exit__(self, *exception: object) -> bool:
        return False

    def download(self, url: str) -> int:
        directory = Path(str(self._options["outtmpl"])).parent
        path = directory / f"BV1xx{len(list(directory.iterdir())):02d}.m4a"
        (directory / f"{path.name}.part").write_bytes(b"partial")
        path.write_bytes(b"tone")
        type(self).downloaded = path
        for hook in self._options["progress_hooks"]:
            hook({"status": "finished", "filename": str(path), "info_dict": self.info})
        return 0


class _FailingYoutubeDL(_FakeYoutubeDL):
    message = "ERROR: download failed"

    def download(self, url: str) -> int:
        raise DownloadError(type(self).message)


class _InvalidUrlYoutubeDL(_FailingYoutubeDL):
    message = "ERROR: [generic] 'not a url' is not a valid URL"


class _HttpErrorYoutubeDL(_FailingYoutubeDL):
    message = (
        "ERROR: [generic] BV1xx: Unable to download webpage: HTTP Error 404: "
        "Not Found (caused by <HTTPError 404: Not Found>)"
    )


class _ColorfulErrorYoutubeDL(_FailingYoutubeDL):
    message = "ERROR: \x1b[0;31mERROR:\x1b[0m [BiliBili] login required"


class _RetcodeYoutubeDL(_FakeYoutubeDL):
    def download(self, url: str) -> int:
        return 3


class _NoMediaYoutubeDL(_FakeYoutubeDL):
    def download(self, url: str) -> int:
        return 0


class _MissingFileYoutubeDL(_FakeYoutubeDL):
    def download(self, url: str) -> int:
        for hook in self._options["progress_hooks"]:
            hook(
                {
                    "status": "finished",
                    "filename": "/nonexistent/BV1xx.m4a",
                    "info_dict": self.info,
                }
            )
        return 0


class _NoMetadataYoutubeDL(_FakeYoutubeDL):
    def download(self, url: str) -> int:
        directory = Path(str(self._options["outtmpl"])).parent
        path = directory / "BV1xx.m4a"
        path.write_bytes(b"tone")
        for hook in self._options["progress_hooks"]:
            hook({"status": "finished", "filename": str(path)})
        return 0


class _MissingTitleYoutubeDL(_FakeYoutubeDL):
    info = {key: value for key, value in _VIDEO_INFO.items() if key != "title"}


class _BareMetadataYoutubeDL(_FakeYoutubeDL):
    info = {
        "id": "BV1xx",
        "title": "bare video",
        "webpage_url": "https://www.bilibili.com/video/BV1xx",
    }


class _RepeatedFinishYoutubeDL(_FakeYoutubeDL):
    info = {**_VIDEO_INFO, "title": "second title"}

    def download(self, url: str) -> int:
        directory = Path(str(self._options["outtmpl"])).parent
        path = directory / "BV1xx.m4a"
        path.write_bytes(b"tone")
        for hook in self._options["progress_hooks"]:
            hook(
                {
                    "status": "finished",
                    "filename": str(path),
                    "info_dict": {**_VIDEO_INFO, "title": "first title"},
                }
            )
            hook({"status": "finished", "filename": str(path), "info_dict": self.info})
        return 0


class _SlowYoutubeDL(_FakeYoutubeDL):
    started = threading.Event()
    release = threading.Event()

    def download(self, url: str) -> int:
        type(self).started.set()
        type(self).release.wait(5.0)
        return super().download(url)


class BiliAudioTests(unittest.IsolatedAsyncioTestCase):
    def _patch_youtube_dl(self, fake: type) -> None:
        patcher = patch("services.bili_audio.bili_audio.yt_dlp.YoutubeDL", fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _create(self, cookie_file: Path | None = None) -> BiliAudio:
        downloader = BiliAudio(cookie_file)
        self.addCleanup(downloader.cleanup)
        return downloader

    def test_rejects_a_cookie_file_that_does_not_exist(self) -> None:
        with self.assertRaisesRegex(ValueError, "is not a file"):
            BiliAudio(Path("/nonexistent/cookies.txt"))

    async def test_passes_the_cookie_file_to_yt_dlp(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".txt") as cookie_file:
            cookie_file.write("# Netscape HTTP Cookie File\n")
            cookie_file.flush()
            self._patch_youtube_dl(cast(Any, _FakeYoutubeDL))

            downloader = self._create(Path(cookie_file.name))
            await downloader.fetch("https://www.bilibili.com/video/BV1xx")

        self.assertEqual(_FakeYoutubeDL.options["cookiefile"], cookie_file.name)

    async def test_omits_the_cookie_file_when_none_is_given(self) -> None:
        self._patch_youtube_dl(cast(Any, _FakeYoutubeDL))

        downloader = self._create()
        await downloader.fetch("https://www.bilibili.com/video/BV1xx")

        self.assertNotIn("cookiefile", _FakeYoutubeDL.options)

    async def test_downloads_in_one_mebibyte_chunks(self) -> None:
        self._patch_youtube_dl(cast(Any, _FakeYoutubeDL))

        downloader = self._create()
        await downloader.fetch("https://www.bilibili.com/video/BV1xx")

        self.assertEqual(_FakeYoutubeDL.options["http_chunk_size"], 1024 * 1024)

    async def test_fetch_returns_a_pending_future(self) -> None:
        self._patch_youtube_dl(cast(Any, _FakeYoutubeDL))

        future = self._create().fetch("https://www.bilibili.com/video/BV1xx")

        self.assertIsInstance(future, asyncio.Future)
        track = await future
        self.assertTrue(track.source._path.is_file())
        track.source.cleanup()

    async def test_returns_the_track_of_the_downloaded_file(self) -> None:
        self._patch_youtube_dl(cast(Any, _FakeYoutubeDL))

        track = await self._create().fetch("https://www.bilibili.com/video/BV1xx")

        self.assertTrue(track.source._path.is_file())
        self.assertTrue(track.source._path.parent.is_dir())
        self.assertEqual(track.title, "a bilibili video")
        self.assertEqual(track.uploader, "alpha")
        self.assertEqual(track.uploader_id, "12345")
        self.assertEqual(track.video_id, "BV1xx")
        self.assertEqual(track.duration, 33.5)
        self.assertEqual(track.webpage_url, "https://www.bilibili.com/video/BV1xx")

    async def test_keeps_the_last_video_information(self) -> None:
        self._patch_youtube_dl(cast(Any, _RepeatedFinishYoutubeDL))

        track = await self._create().fetch("https://www.bilibili.com/video/BV1xx")

        self.assertEqual(track.title, "second title")

    async def test_reports_absent_optional_information_as_none(self) -> None:
        self._patch_youtube_dl(cast(Any, _BareMetadataYoutubeDL))

        track = await self._create().fetch("https://www.bilibili.com/video/BV1xx")

        self.assertIsNone(track.uploader)
        self.assertIsNone(track.uploader_id)
        self.assertIsNone(track.duration)

    async def test_cleanup_removes_the_file_but_keeps_the_directory(self) -> None:
        self._patch_youtube_dl(cast(Any, _FakeYoutubeDL))
        downloader = self._create()
        track = await downloader.fetch("https://www.bilibili.com/video/BV1xx")
        directory = track.source._path.parent

        track.source.cleanup()

        self.assertFalse(track.source._path.exists())
        self.assertTrue(directory.is_dir())

    async def test_cleanup_of_one_track_keeps_the_file_of_another(self) -> None:
        self._patch_youtube_dl(cast(Any, _FakeYoutubeDL))
        downloader = self._create()
        first = await downloader.fetch("https://www.bilibili.com/video/BV1xx")
        second = await downloader.fetch("https://www.bilibili.com/video/BV1yy")
        self.assertNotEqual(first.source._path, second.source._path)

        first.source.cleanup()

        self.assertFalse(first.source._path.exists())
        self.assertTrue(second.source._path.is_file())
        second.source.cleanup()

    async def test_removes_the_directory_on_cleanup(self) -> None:
        self._patch_youtube_dl(cast(Any, _FakeYoutubeDL))
        downloader = BiliAudio()
        track = await downloader.fetch("https://www.bilibili.com/video/BV1xx")
        directory = track.source._path.parent

        downloader.cleanup()

        self.assertFalse(directory.exists())

    async def test_rejects_a_download_without_media_file(self) -> None:
        self._patch_youtube_dl(cast(Any, _NoMediaYoutubeDL))

        with self.assertRaises(BiliAudioError):
            await self._create().fetch("https://www.bilibili.com/video/BV1xx")

    async def test_rejects_a_recorded_file_that_is_missing(self) -> None:
        self._patch_youtube_dl(cast(Any, _MissingFileYoutubeDL))

        with self.assertRaises(BiliAudioError):
            await self._create().fetch("https://www.bilibili.com/video/BV1xx")

    async def test_rejects_a_download_without_video_information(self) -> None:
        self._patch_youtube_dl(cast(Any, _NoMetadataYoutubeDL))
        downloader = self._create()

        with self.assertRaisesRegex(BiliAudioError, "no video information"):
            await downloader.fetch("https://www.bilibili.com/video/BV1xx")

        self.assertEqual(list(downloader._directory.iterdir()), [])

    async def test_rejects_video_information_without_a_title(self) -> None:
        _MissingTitleYoutubeDL.downloaded = None
        self._patch_youtube_dl(cast(Any, _MissingTitleYoutubeDL))

        with self.assertRaisesRegex(BiliAudioError, "no title"):
            await self._create().fetch("https://www.bilibili.com/video/BV1xx")

        path = _MissingTitleYoutubeDL.downloaded
        assert path is not None
        self.assertFalse(path.exists())

    async def test_propagates_download_failure(self) -> None:
        self._patch_youtube_dl(cast(Any, _FailingYoutubeDL))

        with self.assertRaisesRegex(BiliAudioError, "download failed"):
            await self._create().fetch("https://www.bilibili.com/video/BV1xx")

    async def test_reports_an_invalid_url_from_yt_dlp(self) -> None:
        self._patch_youtube_dl(cast(Any, _InvalidUrlYoutubeDL))

        with self.assertRaises(BiliAudioError) as raised:
            await self._create().fetch("not a url")

        self.assertEqual(
            str(raised.exception), "[generic] 'not a url' is not a valid URL"
        )

    async def test_reports_an_http_error_from_yt_dlp(self) -> None:
        self._patch_youtube_dl(cast(Any, _HttpErrorYoutubeDL))

        with self.assertRaises(BiliAudioError) as raised:
            await self._create().fetch("https://www.bilibili.com/video/BV1xx")

        self.assertEqual(
            str(raised.exception),
            "[generic] BV1xx: Unable to download webpage: HTTP Error 404: "
            "Not Found (caused by <HTTPError 404: Not Found>)",
        )

    async def test_strips_color_escapes_and_repeated_error_prefixes(self) -> None:
        self._patch_youtube_dl(cast(Any, _ColorfulErrorYoutubeDL))

        with self.assertRaises(BiliAudioError) as raised:
            await self._create().fetch("https://www.bilibili.com/video/BV1xx")

        self.assertEqual(str(raised.exception), "[BiliBili] login required")

    async def test_reports_a_non_zero_return_code(self) -> None:
        self._patch_youtube_dl(cast(Any, _RetcodeYoutubeDL))

        with self.assertRaisesRegex(BiliAudioError, "3 failed download"):
            await self._create().fetch("https://www.bilibili.com/video/BV1xx")

    async def test_cancel_deletes_the_file_of_the_finished_download(self) -> None:
        _SlowYoutubeDL.started.clear()
        _SlowYoutubeDL.release.clear()
        _SlowYoutubeDL.downloaded = None
        self._patch_youtube_dl(cast(Any, _SlowYoutubeDL))

        downloader = self._create()
        task = downloader.fetch("https://www.bilibili.com/video/BV1xx")
        await asyncio.to_thread(_SlowYoutubeDL.started.wait, 5.0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        _SlowYoutubeDL.release.set()

        for _ in range(200):
            path = _SlowYoutubeDL.downloaded
            if path is not None and not path.exists():
                return
            await asyncio.sleep(0.02)
        self.fail("the cancelled download kept its file")
