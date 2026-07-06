"""Test-only in-memory audio fakes.

Project rule: fakes live in tests/, are never imported by production code,
and no demo or benchmark may run on them -- they exist purely to let unit
tests exercise higher layers without a real audio device.
"""

from __future__ import annotations

import random
import threading
from queue import Queue
from typing import Callable, Optional

from susurra.audio import AudioLayer, _check_payload_size

# Sentinel pushed onto a FakeAudioLayer's delivery queue to wake and stop
# its delivery thread. Distinct from any real payload (which is always a
# non-empty bytes object).
_STOP = object()


def _corrupt_one_byte(payload: bytes, rng: random.Random) -> bytes:
    """Flip a single random byte in `payload`, keeping the same length."""
    data = bytearray(payload)
    idx = rng.randrange(len(data))
    original = data[idx]
    new_byte = rng.randrange(255)
    if new_byte >= original:
        new_byte += 1  # skip the original value so the byte actually changes
    data[idx] = new_byte
    return bytes(data)


class FakeAudioLayer(AudioLayer):
    """In-memory AudioLayer, linked to a peer for delivery.

    `send()` enqueues the payload (subject to fault injection) onto the
    peer's delivery queue; a dedicated daemon thread per endpoint drains
    that queue and invokes the registered `on_payload` callback, so
    callbacks never run reentrantly inside `send`.
    """

    def __init__(
        self,
        rng: random.Random,
        drop_rate: float = 0.0,
        corrupt_rate: float = 0.0,
        name: str = "",
    ) -> None:
        self._rng = rng
        self.drop_rate = drop_rate
        self.corrupt_rate = corrupt_rate
        self.name = name

        self.sent_log: list[bytes] = []

        self._peer: Optional["FakeAudioLayer"] = None
        self._on_payload: Optional[Callable[[bytes], None]] = None

        self._delivery_queue: "Queue[object]" = Queue()
        self._stopped = threading.Event()
        self._thread = threading.Thread(
            target=self._delivery_loop, daemon=True, name=f"fake-audio-{name}"
        )
        self._thread.start()

    def _link(self, peer: "FakeAudioLayer") -> None:
        self._peer = peer

    # -- AudioLayer interface -------------------------------------------------

    def send(self, payload: bytes) -> None:
        _check_payload_size(payload)
        self.sent_log.append(payload)

        peer = self._peer
        if peer is None:
            raise RuntimeError("FakeAudioLayer is not linked to a peer")

        if self._rng.random() < self.drop_rate:
            return  # dropped in transit, never reaches the peer

        delivered = payload
        if self._rng.random() < self.corrupt_rate:
            delivered = _corrupt_one_byte(payload, self._rng)

        peer._delivery_queue.put(delivered)

    def start_listening(self, on_payload: Callable[[bytes], None]) -> None:
        self._on_payload = on_payload

    def is_channel_busy(self) -> bool:
        return False

    def stop(self) -> None:
        if self._stopped.is_set():
            return
        self._stopped.set()
        self._delivery_queue.put(_STOP)
        self._thread.join(timeout=1.0)

    # -- internals -------------------------------------------------------------

    def _delivery_loop(self) -> None:
        while True:
            item = self._delivery_queue.get()
            if item is _STOP:
                return
            on_payload = self._on_payload
            if on_payload is not None:
                on_payload(item)  # type: ignore[arg-type]


def make_fake_audio_pair(
    drop_rate: float = 0.0, corrupt_rate: float = 0.0, seed: int = 0
) -> tuple[FakeAudioLayer, FakeAudioLayer]:
    """Create two linked in-memory audio endpoints.

    `a.send(x)` delivers `x` to `b`'s `on_payload` callback (registered via
    `b.start_listening`) and vice versa. Both endpoints share one seeded
    `random.Random(seed)` for fault injection, so a given seed produces a
    deterministic sequence of drops/corruptions across the whole pair.
    """
    rng = random.Random(seed)
    a = FakeAudioLayer(rng, drop_rate=drop_rate, corrupt_rate=corrupt_rate, name="a")
    b = FakeAudioLayer(rng, drop_rate=drop_rate, corrupt_rate=corrupt_rate, name="b")
    a._link(b)
    b._link(a)
    return a, b
