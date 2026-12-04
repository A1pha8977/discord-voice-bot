"""Tests for the queue of the playback voice client."""

import unittest
from itertools import count
from typing import cast
from unittest.mock import patch

from services.voice_manager.playback_item import (
    PlaybackHandle,
    PlaybackItem,
    PlaybackPriority,
    PlaybackSpec,
)
from services.voice_manager.playback_voice_client import (
    PlaybackVoiceClient,
    _PlaybackQueue,
)


class _Item:
    """Stand-in that carries the spec and the preload the queue asks about."""

    def __init__(
        self, kind: str, name: str, priority: PlaybackPriority = PlaybackPriority.LOW
    ) -> None:
        self.spec = PlaybackSpec(kind=kind, name=name, priority=priority)
        self.preloaded = False

    def preload(self) -> None:
        self.preloaded = True

    def __repr__(self) -> str:
        return f"_Item({self.spec.name})"


def _item(
    kind: str = "audio",
    name: str = "item",
    priority: PlaybackPriority = PlaybackPriority.LOW,
) -> PlaybackItem:
    return cast(PlaybackItem, _Item(kind, name, priority))


def _client() -> PlaybackVoiceClient:
    client = PlaybackVoiceClient.__new__(PlaybackVoiceClient)
    client._closed = False
    client._task = None
    client._current_playback = None
    client._current_playback_seq = None
    client._pending_playback = None
    client._playback_queue = _PlaybackQueue(maxsize=client.PLAYBACK_MAX_SIZE + 10)
    client._playback_seq = count()
    client._volume = {}
    return client


def _enqueue(
    client: PlaybackVoiceClient, item: PlaybackItem, seq: int | None = None
) -> int:
    sequence = next(client._playback_seq) if seq is None else seq
    client._playback_queue.put_nowait((item.spec.priority, sequence, item))
    return sequence


class PlaybackQueueTests(unittest.IsolatedAsyncioTestCase):
    def test_reports_nothing_when_idle(self) -> None:
        self.assertEqual(_client().playbacks(), [])

    def test_orders_current_then_pending_then_queued(self) -> None:
        client = _client()
        current = _item(name="current")
        pending = _item(name="pending")
        low = _item(name="low", priority=PlaybackPriority.LOW)
        high = _item(name="high", priority=PlaybackPriority.HIGH)
        client._current_playback = current
        client._pending_playback = pending
        _enqueue(client, low)
        _enqueue(client, high)

        self.assertEqual(client.playbacks(), [current, pending, high, low])

    def test_keeps_only_the_requested_kind(self) -> None:
        client = _client()
        audio = _item(kind="audio", name="audio")
        speech = _item(kind="tts", name="speech")
        client._current_playback = speech
        _enqueue(client, audio)
        _enqueue(client, speech)

        self.assertEqual(client.playbacks("audio"), [audio])
        self.assertEqual(client.playbacks("tts"), [speech, speech])
        self.assertEqual(client.playbacks(), [speech, audio, speech])

    def test_rejects_a_blank_kind(self) -> None:
        with self.assertRaisesRegex(ValueError, "kind"):
            _client().playbacks(" ")

    def test_rejects_a_closed_client(self) -> None:
        client = _client()
        client._closed = True

        with self.assertRaisesRegex(RuntimeError, "closed"):
            client.playbacks()

    async def test_reports_the_item_the_worker_waits_for(self) -> None:
        client = _client()
        item = _item(name="waits")
        sequence = _enqueue(client, item)
        seen: list[list[PlaybackHandle]] = []

        async def wait_until_ready(
            instance: PlaybackVoiceClient, waited_item: PlaybackItem
        ) -> bool:
            seen.append(instance.playbacks())
            return True

        with patch.object(PlaybackVoiceClient, "_wait_until_ready", wait_until_ready):
            ready_item, ready_sequence = await client._get_ready_item()

        self.assertIs(ready_item, item)
        self.assertEqual(ready_sequence, sequence)
        self.assertEqual(seen, [[item]])
        self.assertIsNone(client._pending_playback)


if __name__ == "__main__":
    unittest.main()
