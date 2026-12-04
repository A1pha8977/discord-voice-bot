import asyncio
import logging
from collections.abc import Callable
from itertools import count
from typing import Any

from discord import AudioSource, Client, Guild, VoiceClient, abc

from services.voice_manager._internal.playback_audio_source import PlaybackAudioSource
from services.voice_manager.errors import (
    VoiceChannelDisconnected,
    VoiceManagerError,
    VoiceManagerQueueFullError,
)
from services.voice_manager.playback_item import (
    PlaybackHandle,
    PlaybackItem,
    PlaybackSpec,
    PlaybackStatus,
)

_logger = logging.getLogger(__name__)


class _PlaybackQueue(asyncio.PriorityQueue[tuple[int, int, PlaybackItem]]):
    """Priority queue of playback items that also tracks what it holds.

    ``asyncio.PriorityQueue`` only reveals its entries through ``get``, so this
    subclass keeps them in a second set and reports them without draining the
    queue. An entry is tracked from the moment it is put in until it is taken
    out.

    Every entry is ``(priority, sequence, item)``. The sequence is unique per
    client, so two entries never compare their items, and a duplicate entry is
    never queued.
    """

    def __init__(self, maxsize: int = 0) -> None:
        """Create an empty queue.

        Args:
            maxsize: Maximum number of entries, or 0 for no limit.
        """
        self._waiting: set[tuple[int, int, PlaybackItem]] = set()
        super().__init__(maxsize)

    def put_nowait(self, item: tuple[int, int, PlaybackItem]) -> None:
        """Add ``item`` without waiting and start tracking it.

        Args:
            item: Priority, sequence and playback item to queue.

        Raises:
            asyncio.QueueFull: The queue already holds ``maxsize`` items.
        """
        super().put_nowait(item)
        self._waiting.add(item)

    async def put(self, item: tuple[int, int, PlaybackItem]) -> None:
        """Add ``item`` once there is room and start tracking it.

        Args:
            item: Priority, sequence and playback item to queue.
        """
        await super().put(item)
        self._waiting.add(item)

    def get_nowait(self) -> tuple[int, int, PlaybackItem]:
        """Take the first entry without waiting and stop tracking it.

        Returns:
            The entry with the lowest priority value and, among equal values,
            the lowest sequence.

        Raises:
            asyncio.QueueEmpty: The queue holds no entry.
        """
        entry = super().get_nowait()
        # ``asyncio.Queue.get`` takes the entry through ``get_nowait``, so the
        # tracking runs twice for one entry and tolerates the second removal.
        self._waiting.discard(entry)
        return entry

    async def get(self) -> tuple[int, int, PlaybackItem]:
        """Take the first entry once one is available and stop tracking it.

        Returns:
            The entry with the lowest priority value and, among equal values,
            the lowest sequence.
        """
        entry = await super().get()
        self._waiting.discard(entry)
        return entry

    def waiting_items(self) -> list[PlaybackItem]:
        """Return the items still queued, in the order they leave the queue.

        The result leaves out the item being played, and the one the worker took
        while it waits for its source, because neither is queued any more.

        Returns:
            The queued items, sorted by priority value and then by sequence.
        """
        return [entry[2] for entry in sorted(self._waiting)]


class PlaybackVoiceClient(VoiceClient):
    """A voice client that plays its own queue of items in order.

    Pass it to ``discord.abc.Connectable.connect`` with ``cls=`` so one
    instance owns the playback state of one guild: the queue, the priority, the
    per-kind volume and the worker task. Submitters enqueue audio with
    ``plan``; ``play`` is reserved for the worker. ``cleanup``, called by the
    library on disconnect, fails the items that did not finish and releases the
    connection.

    Every method runs on the event loop thread that owns the client, except
    ``read`` of the submitted sources, which the Discord player thread drives.
    """

    READINESS_TIMEOUT = 15.0
    """Seconds to wait for the source of one item before requeueing it."""

    PLAYBACK_MAX_SIZE = 50
    """Queued items accepted before ``plan`` reports a full queue.

    ``__init__`` gives the queue ten extra slots, so the item that preemption
    puts back still fits while the newcomer that interrupted it is on its way
    out. The extra slots are not offered to callers: ``plan`` keeps this
    number as its limit.
    """

    def __init__(self, client: Client, channel: abc.Connectable) -> None:
        """Create an idle voice client for one guild.

        The playback worker is not started here: ``start`` is called once the
        connection is up, and every queued item waits until it runs.

        Args:
            client: Bot client that owns the connection.
            channel: Voice channel being connected to.
        """
        self._closed = False
        self._task: asyncio.Task[None] | None = None
        self._current_playback: PlaybackItem | None = None
        self._current_playback_seq: int | None = None
        self._pending_playback: PlaybackItem | None = None
        self._playback_queue = _PlaybackQueue(maxsize=self.PLAYBACK_MAX_SIZE + 10)
        self._playback_seq = count()
        self._volume: dict[str, float] = {}
        super().__init__(client, channel)

    def plan(
        self,
        audio: AudioSource,
        spec: PlaybackSpec,
        *,
        before_play_callback: Callable[[PlaybackHandle], None] | None = None,
        finished_callback: Callable[[PlaybackHandle], None] | None = None,
        failed_callback: Callable[[PlaybackHandle], None] | None = None,
    ) -> PlaybackHandle:
        """Enqueue one audio source and return the handle of its item.

        The item plays after the items that were enqueued before it with the
        same or a higher priority. A higher priority item that outranks the
        current one also interrupts and resumes it later. Ownership of ``audio``
        transfers to the returned item, which releases it on a terminal state.

        Args:
            audio: Source to play.
            spec: Kind, name and priority described by the submitter. The kind
                selects the volume applied when the item starts.
            before_play_callback: Called on the owning loop right before the
                source is submitted, once per item.
            finished_callback: Called when playback finishes normally.
            failed_callback: Called when playback fails or is rejected.

        Returns:
            The created item. Inspect ``status()`` to learn whether it was
            accepted by the queue.

        Raises:
            RuntimeError: The voice client is closed.
            VoiceManagerQueueFullError: The queue already holds
                ``PLAYBACK_MAX_SIZE`` items. The caller keeps ownership of
                ``audio`` and must release it.
        """
        if self._closed:
            raise RuntimeError("playback voice client is closed")
        if self.is_full():
            raise VoiceManagerQueueFullError()
        item = PlaybackItem(
            PlaybackAudioSource(audio, asyncio.get_running_loop()),
            spec,
            before_play_callback=before_play_callback,
            finished_callback=finished_callback,
            failed_callback=failed_callback,
        )
        self._playback_queue.put_nowait(
            (item.spec.priority, next(self._playback_seq), item)
        )
        if (
            self._current_playback is not None
            and item.spec.priority < self._current_playback.spec.priority
        ):
            item.preload()
            item.set_ready_callback(lambda e: self._on_playback_item_ready(item, e))
        return item

    def start(self) -> None:
        """Start the playback worker unless it is already running.

        Raises:
            RuntimeError: The voice client is closed.
        """
        if self._closed:
            raise RuntimeError("playback voice client is closed")
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.get_running_loop().create_task(self._work())

    def _on_playback_item_ready(
        self, item: PlaybackItem, e: BaseException | None
    ) -> None:
        """React to the prefetch of an item that was preloaded by ``plan``.

        A prefetch failure fails the item, because the worker would otherwise
        wait for audio that will never arrive. A successful prefetch tries to
        interrupt the current item. Items that already left the waiting state,
        for example because they were cancelled meanwhile, are ignored.

        Args:
            item: Item whose prefetch finished.
            e: Error reported by the prefetch, or None on success.
        """
        if self._closed or item.status() != PlaybackStatus.WAITING:
            return
        if e is not None:
            try:
                item.fail(e)
            except RuntimeError:
                _logger.exception("Failed to fail the item: guild=%s", self.guild.name)
            return
        self._try_interrupt_current(item)

    def _try_interrupt_current(self, new_item: PlaybackItem) -> None:
        """Interrupt the current item when ``new_item`` outranks it and requeue it.

        The new item must already be ready, which the ready callback guarantees.
        The interrupted item keeps its source, so it continues from the
        interrupted position when the worker picks it up again. A current item
        that is not playing or paused, or an item that cannot be requeued because
        the queue is full, is left alone; the full queue case fails the
        interrupted item instead.
        """
        if self._closed:
            return
        current = self._current_playback
        if current is None or new_item.spec.priority >= current.spec.priority:
            return
        if current.status() not in {PlaybackStatus.PLAYING, PlaybackStatus.PAUSED}:
            return
        assert self._current_playback_seq is not None
        current.interrupt()
        # Requeue with the sequence assigned on the first enqueue: a fresh
        # sequence would place the item behind the items that were already
        # waiting with the same priority, while the original one makes the
        # resumed item land in front of them without touching their order.
        try:
            self._playback_queue.put_nowait(
                (current.spec.priority, self._current_playback_seq, current)
            )
        except asyncio.QueueFull:
            current.fail(VoiceManagerQueueFullError())

    def is_full(self) -> bool:
        """Report whether the queue holds ``PLAYBACK_MAX_SIZE`` items.

        The queue accepts a few more items than that limit, so interrupting an
        item can always put it back without failing it.

        Returns:
            True when a new ``plan`` call would report a full queue.

        Raises:
            RuntimeError: The voice client is closed.
        """
        if self._closed:
            raise RuntimeError("playback voice client is closed")
        return self._playback_queue.qsize() >= self.PLAYBACK_MAX_SIZE

    def playbacks(self, kind: str | None = None) -> list[PlaybackHandle]:
        """Return the items of this guild in the order they play.

        Args:
            kind: Kind to keep, for example ``audio``. Every kind is returned
                when it is None.

        Returns:
            The item playing now, the one the worker took and waits for, and the
            queued items, in that order. Items of another kind are left out when
            ``kind`` is given.

        Raises:
            RuntimeError: The voice client is closed.
            ValueError: ``kind`` is given but contains whitespace only.
        """
        if self._closed:
            raise RuntimeError("playback voice client is closed")
        if kind is not None and not kind.strip():
            raise ValueError(f"kind must not be empty, got {kind!r}")
        items: list[PlaybackHandle] = [
            item
            for item in (self._current_playback, self._pending_playback)
            if item is not None
        ]
        items.extend(self._playback_queue.waiting_items())
        if kind is None:
            return items
        return [item for item in items if item.spec.kind == kind]

    def play(self, *args: Any, **kwargs: Any) -> None:
        """Forward a prepared source to the Discord player, worker only.

        The playback worker reaches this method through ``PlaybackItem.play``
        after the source is ready. The arguments are forwarded unchanged to
        ``discord.VoiceClient.play``.

        WARNING: ``plan()`` is the way to play something. It owns the queue, the
        priority, the volume and the callbacks, and a source submitted here is
        unknown to all of them.

        Args:
            *args: Positional arguments of ``VoiceClient.play``, the first being
                the source to stream.
            **kwargs: Keyword arguments of ``VoiceClient.play``, for example
                ``after``, the callback invoked once the source ends.

        Raises:
            RuntimeError: This client is closed.
            discord.ClientException: The voice connection is gone, another
                source is already playing, or an opus source was supplied while
                the opus library is unavailable.
        """
        if self._closed:
            raise RuntimeError("playback voice client is closed")
        return super().play(*args, **kwargs)

    def is_playing(self) -> bool:
        """Report whether the current item is playing.

        Returns:
            True when an item is in the ``PLAYING`` state. False when the queue
            is idle or the current item is paused.
        """
        current = self._current_playback
        return current is not None and current.status() is PlaybackStatus.PLAYING

    def is_paused(self) -> bool:
        """Report whether the current item is paused.

        Returns:
            True when an item is in the ``PAUSED`` state. False when the queue is
            idle or the current item is playing.
        """
        current = self._current_playback
        return current is not None and current.status() is PlaybackStatus.PAUSED

    def pause(self) -> None:
        """Pause the item that is currently playing.

        Pauses the player and moves the item to ``PAUSED``, so the worker keeps
        waiting on the same item and ``resume`` continues it from the current
        position. A paused item can still be interrupted, cancelled or skipped.

        Does nothing when the client is closed or no item is playing.
        """
        if self._closed:
            return
        current = self._current_playback
        if current is None or current.status() is not PlaybackStatus.PLAYING:
            return
        super().pause()
        current.mark_paused()

    def resume(self) -> None:
        """Resume the item that is currently paused.

        Resumes the player and moves the item back to ``PLAYING``, so the worker
        keeps waiting on it until it finishes or is interrupted.

        Does nothing when the client is closed or no item is paused.
        """
        if self._closed:
            return
        current = self._current_playback
        if current is None or current.status() is not PlaybackStatus.PAUSED:
            return
        super().resume()
        current.mark_playing()

    def stop(self) -> None:
        """Stop the player without touching the item state machine.

        The call is forwarded unchanged to ``discord.VoiceClient.stop``, and
        the stopped source reports its end through the ``after`` callback. A
        closed client ignores it, because ``disconnect`` and ``PlaybackItem``
        cancellation both reach this method while the client may already be
        closing.

        WARNING: ``cancel_current()`` is the way to stop playback. It cancels the
        item, releases its source and frees the worker for the next item, while a
        direct call leaves that bookkeeping to the callback.
        """
        if self._closed:
            return
        return super().stop()

    def cancel_current(self) -> bool:
        """Cancel the item that is playing or paused.

        Returns:
            True when an item was cancelled, False when nothing was playing or
            the item already reached a terminal state.

        Raises:
            RuntimeError: The playback voice client is closed.
        """
        if self._closed:
            raise RuntimeError("playback voice client is closed")
        current = self._current_playback
        if current is None:
            return False
        self._current_playback = None
        self._current_playback_seq = None
        current.cancel()
        return current.status() is PlaybackStatus.CANCELLED

    def set_volume(self, kind: str, volume: float) -> None:
        """Set the volume of one kind, for this and later playbacks.

        The value also applies to the item that is playing right now when it
        belongs to ``kind``; other kinds and other clients keep their own.

        Args:
            kind: Group name of the playback, for example ``tts``.
            volume: ``0.0`` is silence and ``1.0`` keeps the source level.

        Raises:
            ValueError: The kind is empty or contains whitespace only, or the
                volume is outside ``0.0`` to ``2.0``.
        """
        if not kind.strip():
            raise ValueError(f"kind must not be empty, got {kind!r}")
        if not 0.0 <= volume <= 2.0:
            raise ValueError(f"volume must be between 0.0 and 2.0, got {volume}")
        self._volume[kind] = volume
        current = self._current_playback
        if current is not None and current.spec.kind == kind:
            current.set_volume(volume)

    def get_volume(self, kind: str) -> float:
        """Return the volume of one kind.

        Args:
            kind: Group name of the playback, for example ``tts``.

        Returns:
            The stored multiplier, or ``1.0`` when the kind was never set.

        Raises:
            ValueError: The kind is empty or contains whitespace only.
        """
        if not kind.strip():
            raise ValueError(f"kind must not be empty, got {kind!r}")
        return self._volume.get(kind, 1.0)

    def cleanup(self) -> None:
        """Fail the playing, waiting and queued items, then release the connection.

        Items killed by the connection going away are failed rather than
        cancelled: ``cancel`` reports a request of the submitter, and a reader
        of ``failed_reason()`` must be able to tell the two apart.

        The worker task is only asked to stop; await ``wait_closed`` to
        observe that it actually finished.
        """
        if self._closed:
            return
        self._closed = True
        try:
            if self._task is not None and not self._task.done():
                self._task.cancel()
            current = self._current_playback
            self._current_playback = None
            self._current_playback_seq = None
            pending = self._pending_playback
            self._pending_playback = None
            if current is not None:
                self._fail_item_on_disconnect(current)
            if pending is not None:
                self._fail_item_on_disconnect(pending)
            while not self._playback_queue.empty():
                _, _, item = self._playback_queue.get_nowait()
                self._fail_item_on_disconnect(item)
        finally:
            super().cleanup()

    async def wait_closed(self) -> None:
        """Wait until the worker task stopped after ``cleanup``.

        Cancellation of a task is only scheduled by ``cleanup()``, so this call
        is the way to observe that the worker really returned. It returns
        immediately when the client never started a worker.
        """
        task = self._task
        if task is None:
            return
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            _logger.exception("Playback worker failed: guild=%s", self.guild.name)

    def _fail_item_on_disconnect(self, item: PlaybackItem) -> None:
        """Fail ``item`` with ``VoiceChannelDisconnected`` unless it is done.

        Only an item that never reached a terminal state is failed: an item
        finished, failed or cancelled earlier keeps its own outcome, and
        ``PlaybackItem.fail`` rejects terminal items anyway.
        """
        if item.status() in {
            PlaybackStatus.CANCELLED,
            PlaybackStatus.FAILED,
            PlaybackStatus.FINISHED,
        }:
            return
        try:
            item.fail(VoiceChannelDisconnected())
        except Exception:
            _logger.exception(
                "Failed to fail the playback item: guild=%s playback=%s",
                self.guild.name,
                item.spec.name,
            )

    async def _work(self) -> None:
        """Play the queued items one after another until the client closes.

        Each item is taken when its source is ready, played, then awaited until
        it reaches a terminal state or is interrupted. A failure fails the item
        and keeps the worker alive, so one broken source cannot stall the queue.
        Cancellation, which ``cleanup`` requests, ends the loop.
        """
        while not self._closed:
            try:
                item, seq = await self._get_ready_item()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception(
                    "Failed to take a playback item: guild=%s", self.guild.name
                )
                await asyncio.sleep(0.05)
                continue
            self._current_playback = item
            self._current_playback_seq = seq
            try:
                if not self.is_connected():
                    self._fail_item_on_disconnect(item)
                    continue
                item.set_volume(self._volume.get(item.spec.kind, 1.0))
                item.play(self)
                while item.status() not in {
                    PlaybackStatus.CANCELLED,
                    PlaybackStatus.FINISHED,
                    PlaybackStatus.FAILED,
                    PlaybackStatus.INTERRUPTED,
                }:
                    await asyncio.sleep(0.05)
            except Exception as error:
                if isinstance(error, VoiceManagerError):
                    _logger.warning(
                        "Playback item failed: guild=%s playback=%s reason=%r",
                        self.guild.name,
                        item.spec.name,
                        error,
                    )
                else:
                    _logger.exception(
                        "Playback item failed: guild=%s playback=%s",
                        self.guild.name,
                        item.spec.name,
                    )
                try:
                    item.fail(error)
                except Exception:
                    _logger.exception(
                        "Failed to finalize playback item: guild=%s playback=%s",
                        self.guild.name,
                        item.spec.name,
                    )
            finally:
                self._current_playback = None
                self._current_playback_seq = None

    async def _get_ready_item(self) -> tuple[PlaybackItem, int]:
        """Take the next queued item whose source produced audio.

        Items whose source is still not ready after ``READINESS_TIMEOUT`` are put
        back at the tail of the queue, so an upstream that produces nothing does
        not block the items behind it.

        Returns:
            The ready item and the sequence assigned when it was enqueued.
        """
        ready_item: PlaybackItem | None = None
        ready_item_seq: int | None = None
        while ready_item is None or ready_item_seq is None:
            _, seq, item = await self._playback_queue.get()
            self._pending_playback = item
            try:
                item.preload()
                ready = await self._wait_until_ready(item)
            finally:
                self._pending_playback = None
            if ready:
                ready_item = item
                ready_item_seq = seq
            else:
                self._requeue_unready(item)
        return ready_item, ready_item_seq

    async def _wait_until_ready(self, item: PlaybackItem) -> bool:
        """Wait up to ``READINESS_TIMEOUT`` for the source of ``item``.

        Args:
            item: Item to wait for.

        Returns:
            True when the source became ready or the item left the waiting
            states on its own; False when the timeout expired first.
        """
        waited = 0.0
        while not item.is_ready() and item.status() in {
            PlaybackStatus.WAITING,
            PlaybackStatus.INTERRUPTED,
        }:
            if waited >= self.READINESS_TIMEOUT:
                return False
            await asyncio.sleep(0.05)
            waited += 0.05
        return True

    def _requeue_unready(self, item: PlaybackItem) -> None:
        """Put an item that never became ready back at the tail of the queue.

        The item keeps its priority but receives a fresh sequence, so the items
        that were waiting behind it are played first instead of blocking on a
        source that produces no audio. An item that no longer fits is failed
        because it has nowhere left to wait.

        Args:
            item: Item whose source timed out while waiting for audio.
        """
        _logger.warning(
            "Playback item is not ready, requeued: guild=%s playback=%s",
            self.guild.name,
            item.spec.name,
        )
        try:
            self._playback_queue.put_nowait(
                (item.spec.priority, next(self._playback_seq), item)
            )
        except asyncio.QueueFull:
            item.fail(VoiceManagerQueueFullError())


def get_playback_client(guild: Guild | None) -> PlaybackVoiceClient | None:
    """Return the playback voice client connected to ``guild``.

    Args:
        guild: Guild whose voice connection is queried.

    Returns:
        The client when the bot is in a voice channel of ``guild``, or None when
        the guild is missing, the bot is not connected, or the connection was
        made with a plain ``VoiceClient`` that cannot queue audio.
    """
    if guild is None:
        return None
    voice_client = guild.voice_client
    return voice_client if isinstance(voice_client, PlaybackVoiceClient) else None
