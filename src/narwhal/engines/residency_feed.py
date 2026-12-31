"""ZeroMQ subscriber that feeds engine KV cache events into a residency index."""

from __future__ import annotations

import logging
import threading
import time

import zmq

from .kv_events import CacheEvent, KvEventDecoder
from .residency import DpResidencyIndex, ResidencyIndex
from .residency_state import SAVE_INTERVAL_S, ResidencyState

_END = -1
# Saving blocks event application on the feed thread, so wait at least 20x the previous save
# duration before writing again.
SAVE_SHARE = 20
log = logging.getLogger("narwhal.residency")


def dp_endpoint(endpoint: str, dp_rank: int) -> str:
    """Derive the ZeroMQ endpoint for `dp_rank` from the rank-0 base endpoint."""
    if dp_rank < 0:
        raise ValueError(f"dp_rank must be non-negative, got {dp_rank}")
    if dp_rank == 0:
        return endpoint
    if endpoint.startswith("tcp://"):
        host, sep, raw_port = endpoint.rpartition(":")
        if sep and raw_port.isdigit():
            return f"{host}:{int(raw_port) + dp_rank}"
        raise ValueError(f"cannot offset DP rank {dp_rank} on TCP endpoint {endpoint!r}")
    return f"{endpoint}_dp{dp_rank}"


def _frames(frames: list[bytes]) -> tuple[bytes, bytes, bytes]:
    if len(frames) != 3 or len(frames[1]) != 8:
        raise ValueError(f"cache-event message has {len(frames)} frames; expected 3")
    return frames[0], frames[1], frames[2]


class ResidencyFeed:
    """Background subscriber that applies live and replayed cache events to a residency index."""

    def __init__(
        self,
        index: ResidencyIndex | DpResidencyIndex,
        endpoint: str,
        replay_endpoint: str | None,
        *,
        decoder: KvEventDecoder,
        replay_timeout_s: float = 5.0,
        poll_s: float = 0.2,
        max_replay_rounds: int = 100,
        state: ResidencyState | None = None,
        save_every_s: float = SAVE_INTERVAL_S,
        dp_size: int = 1,
    ) -> None:
        if dp_size < 1:
            raise ValueError(f"dp_size must be at least 1, got {dp_size}")
        if dp_size > 1 and not isinstance(index, DpResidencyIndex):
            raise ValueError("dp_size > 1 requires DpResidencyIndex")
        self.index = index
        self.decoder = decoder
        self.endpoint = endpoint
        self.replay_endpoint = replay_endpoint
        self.replay_timeout_s = replay_timeout_s
        self.poll_s = poll_s
        self.max_replay_rounds = max_replay_rounds
        self.state = state
        self.save_every_s = save_every_s
        self.dp_size = dp_size
        self._save_at = 0.0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="residency-feed", daemon=True)
        self._context = zmq.Context()

    def _decoded(self, payload: bytes) -> list[CacheEvent | None] | None:
        try:
            return self.decoder.decode_batch(payload)
        except ValueError:
            return None

    def _decoded_with_rank(
        self, payload: bytes
    ) -> tuple[list[CacheEvent | None] | None, int | None]:
        try:
            return self.decoder.decode_batch_with_rank(payload)
        except ValueError:
            return None, None

    def start(self) -> None:
        """Start the subscriber thread."""
        self._thread.start()

    def stop(self) -> None:
        """Stop the subscriber thread, terminate ZeroMQ sockets, and persist the index."""
        self._stop.set()
        self._thread.join(timeout=5)
        self._context.term()
        # Skip saving if the feed thread is still alive, since concurrent apply() mutates entries.
        if self.state is not None and not self._thread.is_alive():
            self.state.save(self.index)

    def _save(self) -> None:
        if self.state is None or time.monotonic() < self._save_at:
            return
        started = time.monotonic()
        self.state.save(self.index)
        spent = time.monotonic() - started
        self._save_at = started + max(self.save_every_s, SAVE_SHARE * spent)

    def _replay(
        self, start: int, *, endpoint: str | None = None
    ) -> tuple[list[tuple[int, bytes]], bool] | None:
        target = self.replay_endpoint if endpoint is None else endpoint
        if target is None:
            return None
        dealer = self._context.socket(zmq.DEALER)
        dealer.setsockopt(zmq.LINGER, 0)
        dealer.setsockopt(zmq.RCVHWM, 0)
        dealer.connect(target)
        try:
            dealer.send_multipart([b"", start.to_bytes(8, "big")])
            batches: list[tuple[int, bytes]] = []
            while True:
                if not dealer.poll(int(self.replay_timeout_s * 1000)):
                    return (batches, False) if batches else None
                frames = dealer.recv_multipart()
                if len(frames) < 2:
                    return (batches, False) if batches else None
                sequence = int.from_bytes(frames[-2], "big", signed=True)
                if sequence == _END:
                    return batches, True
                batches.append((sequence, frames[-1]))
        finally:
            dealer.close()

    def _catch_up(self, start: int, until: int | None = None) -> bool | None:
        expected = start
        applied = False
        for _ in range(self.max_replay_rounds):
            if until is not None and expected >= until:
                return True
            result = self._replay(expected)
            if result is None:
                return None
            batches, ended = result
            batches = sorted(b for b in batches if until is None or b[0] < until)
            batches = [b for b in batches if b[0] >= expected]
            if not batches:
                if not ended:
                    return None
                return applied
            if batches[0][0] != expected:
                for sequence, payload in batches:
                    self.index.apply(sequence, self._decoded(payload))
                return True
            for sequence, payload in batches:
                if sequence != expected:
                    break
                self.index.apply(sequence, self._decoded(payload))
                expected += 1
                applied = True
            if ended and expected > batches[-1][0]:
                return True
        return True if until is not None and expected >= until else None

    def _drain(self, subscriber: zmq.Socket) -> None:
        while subscriber.poll(0):
            _, raw, payload = _frames(subscriber.recv_multipart())
            self._receive(int.from_bytes(raw, "big"), payload)

    def _receive(self, sequence: int, payload: bytes) -> None:
        last = self.index.sequence
        start = 0 if last is None else last + 1
        if sequence > start:
            current = self.index.current
            self.index.set_current(False)
            try:
                self._catch_up(start, until=sequence)
            finally:
                self.index.set_current(current)
        self.index.apply(sequence, self._decoded(payload))

    def _apply_rank(
        self, dp_index: DpResidencyIndex, default_rank: int, sequence: int, payload: bytes
    ) -> None:
        events, msg_rank = self._decoded_with_rank(payload)
        target_rank = default_rank if msg_rank is None else msg_rank
        if 0 <= target_rank < self.dp_size:
            dp_index.apply_rank(target_rank, sequence, events)
        else:
            dp_index.lose(f"unexpected data-parallel rank {target_rank}")

    def _catch_up_rank(
        self,
        dp_index: DpResidencyIndex,
        dp_rank: int,
        start: int,
        until: int | None = None,
    ) -> bool | None:
        if self.replay_endpoint is None:
            return None
        endpoint = dp_endpoint(self.replay_endpoint, dp_rank)
        expected = start
        applied = False
        for _ in range(self.max_replay_rounds):
            if until is not None and expected >= until:
                return True
            result = self._replay(expected, endpoint=endpoint)
            if result is None:
                return None
            batches, ended = result
            batches = sorted(b for b in batches if until is None or b[0] < until)
            batches = [b for b in batches if b[0] >= expected]
            if not batches:
                if not ended:
                    return None
                return applied
            if batches[0][0] != expected:
                for sequence, payload in batches:
                    self._apply_rank(dp_index, dp_rank, sequence, payload)
                return True
            for sequence, payload in batches:
                if sequence != expected:
                    break
                self._apply_rank(dp_index, dp_rank, sequence, payload)
                expected += 1
                applied = True
            if ended and expected > batches[-1][0]:
                return True
        return True if until is not None and expected >= until else None

    def _receive_rank(
        self, dp_index: DpResidencyIndex, dp_rank: int, sequence: int, payload: bytes
    ) -> None:
        last = dp_index.rank_sequence(dp_rank)
        start = 0 if last is None else last + 1
        if sequence > start:
            current = dp_index.current
            dp_index.set_current(False)
            try:
                self._catch_up_rank(dp_index, dp_rank, start, until=sequence)
            finally:
                dp_index.set_current(current)
        self._apply_rank(dp_index, dp_rank, sequence, payload)

    def _drain_rank(self, dp_index: DpResidencyIndex, dp_rank: int, subscriber: zmq.Socket) -> None:
        while subscriber.poll(0):
            _, raw, payload = _frames(subscriber.recv_multipart())
            self._receive_rank(dp_index, dp_rank, int.from_bytes(raw, "big"), payload)

    def _run_dp(self, dp_index: DpResidencyIndex) -> None:
        subscribers: list[zmq.Socket] = []
        poller = zmq.Poller()
        try:
            for rank in range(self.dp_size):
                subscriber = self._context.socket(zmq.SUB)
                subscriber.setsockopt(zmq.LINGER, 0)
                subscriber.setsockopt(zmq.RCVHWM, 0)
                subscriber.setsockopt(zmq.SUBSCRIBE, b"")
                subscriber.connect(dp_endpoint(self.endpoint, rank))
                subscribers.append(subscriber)
                poller.register(subscriber, zmq.POLLIN)
            dp_index.set_current(False)
            for rank, subscriber in enumerate(subscribers):
                last = dp_index.rank_sequence(rank)
                history = self._catch_up_rank(dp_index, rank, 0 if last is None else last + 1)
                if history is False and not subscriber.poll(0):
                    dp_index.mark_empty(rank)
                elif history is None:
                    dp_index.lose("cache-event replay is unavailable", rank)
                self._drain_rank(dp_index, rank, subscriber)
            dp_index.set_current(True)
            while not self._stop.is_set():
                self._save()
                ready = dict(poller.poll(int(self.poll_s * 1000)))
                if not ready:
                    continue
                for rank, subscriber in enumerate(subscribers):
                    if subscriber not in ready:
                        continue
                    _, raw, payload = _frames(subscriber.recv_multipart())
                    self._receive_rank(dp_index, rank, int.from_bytes(raw, "big"), payload)
        except Exception as exc:
            if not self._stop.is_set():
                log.exception("cache-event subscription failed")
                dp_index.lose(f"cache-event subscription failed: {type(exc).__name__}")
        finally:
            for subscriber in subscribers:
                subscriber.close()

    def _run(self) -> None:
        if self.dp_size > 1 and isinstance(self.index, DpResidencyIndex):
            self._run_dp(self.index)
            return
        subscriber = self._context.socket(zmq.SUB)
        subscriber.setsockopt(zmq.LINGER, 0)
        subscriber.setsockopt(zmq.RCVHWM, 0)
        subscriber.setsockopt(zmq.SUBSCRIBE, b"")
        try:
            subscriber.connect(self.endpoint)
            self.index.set_current(False)
            last = self.index.sequence
            history = self._catch_up(0 if last is None else last + 1)
            if history is False and not subscriber.poll(0):
                self.index.mark_empty()
            elif history is None:
                self.index.lose("cache-event replay is unavailable")
            self._drain(subscriber)
            self.index.set_current(True)
            while not self._stop.is_set():
                self._save()
                if not subscriber.poll(int(self.poll_s * 1000)):
                    continue
                _, raw, payload = _frames(subscriber.recv_multipart())
                self._receive(int.from_bytes(raw, "big"), payload)
        except Exception as exc:
            if not self._stop.is_set():
                log.exception("cache-event subscription failed")
                self.index.lose(f"cache-event subscription failed: {type(exc).__name__}")
        finally:
            subscriber.close()
