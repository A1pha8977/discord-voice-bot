"""Tests for the playback item description."""

import unittest
from typing import Any, cast

from services.voice_manager.playback_item import PlaybackPriority, PlaybackSpec


class PlaybackSpecTests(unittest.TestCase):
    def _spec(self, **metadata: str) -> PlaybackSpec:
        return PlaybackSpec(
            kind="audio",
            name="alpha: song",
            priority=PlaybackPriority.LOW,
            metadata=metadata,
        )

    def test_metadata_defaults_to_empty(self) -> None:
        spec = PlaybackSpec(
            kind="audio", name="alpha: song", priority=PlaybackPriority.LOW
        )

        self.assertEqual(dict(spec.metadata), {})

    def test_keeps_the_metadata_of_the_submitter(self) -> None:
        spec = self._spec(title="a bilibili video", uploader="alpha")

        self.assertEqual(
            dict(spec.metadata), {"title": "a bilibili video", "uploader": "alpha"}
        )

    def test_rejects_a_blank_metadata_key(self) -> None:
        with self.assertRaisesRegex(ValueError, "metadata key"):
            self._spec(**{" ": "value"})

    def test_rejects_a_metadata_value_that_is_not_text(self) -> None:
        with self.assertRaisesRegex(ValueError, "metadata value"):
            PlaybackSpec(
                kind="audio",
                name="alpha: song",
                priority=PlaybackPriority.LOW,
                metadata=cast(Any, {"duration": 42}),
            )

    def test_reports_an_empty_kind_and_name(self) -> None:
        with self.assertRaisesRegex(ValueError, "kind"):
            PlaybackSpec(kind=" ", name="alpha: song", priority=PlaybackPriority.LOW)
        with self.assertRaisesRegex(ValueError, "name"):
            PlaybackSpec(kind="audio", name=" ", priority=PlaybackPriority.LOW)


if __name__ == "__main__":
    unittest.main()
