"""Audio layer: bytes <-> sound waveform.

This is the lowest layer of Susurra. Nothing above it may know audio
exists -- higher layers (framing, security, MCP) only ever see bytes going
in (`send`) and bytes coming out (the `on_payload` callback given to
`start_listening`).

The module is split into two halves:

- Pure codec helpers (`encode_waveform`, `GgwaveDecoder`) that wrap ggwave
  and never touch a soundcard. These are what tests exercise directly.
- `GgwaveAudio`, the real hardware backend that composes the codec helpers
  with `sounddevice` for playback/capture. Because it needs a working audio
  device, it is not unit-tested end-to-end; `sounddevice` is imported
  lazily inside this class so importing `susurra.audio` never requires
  working audio hardware.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from typing import Callable, Optional

import ggwave

from susurra.config import AudioConfig

logger = logging.getLogger("susurra.audio")

# ggwave's C++ side logs to stderr by default; silence it once, at import
# time, so importing this module doesn't spam the console.
ggwave.disableLog()

MAX_PAYLOAD = 140


def _check_payload_size(payload: bytes) -> None:
    """Shared validation used by every AudioLayer implementation."""
    if not payload:
        raise ValueError("payload must not be empty")
    if len(payload) > MAX_PAYLOAD:
        raise ValueError(
            f"payload of {len(payload)} bytes exceeds MAX_PAYLOAD ({MAX_PAYLOAD})"
        )


class AudioLayer(ABC):
    """Interface every audio backend (real or fake) implements.

    Everything above this layer talks only in terms of this interface, so
    it can be swapped between real hardware (`GgwaveAudio`) and an
    in-memory fake (`tests.fakes.FakeAudioLayer`) without caring which.
    """

    @abstractmethod
    def send(self, payload: bytes) -> None:
        """Transmit `payload`, blocking until fully sent.

        Raises ValueError if `payload` is empty or longer than
        MAX_PAYLOAD bytes.
        """

    @abstractmethod
    def start_listening(self, on_payload: Callable[[bytes], None]) -> None:
        """Begin background listening.

        `on_payload` is invoked, on a background thread, once per decoded
        payload.
        """

    @abstractmethod
    def stop(self) -> None:
        """Stop listening and release resources. Idempotent."""

    @abstractmethod
    def is_channel_busy(self) -> bool:
        """True if the channel currently appears to carry a transmission.

        Used for listen-before-transmit courtesy by higher layers.
        """


# ---------------------------------------------------------------------------
# Pure codec helpers -- no hardware, safe to unit test directly.
# ---------------------------------------------------------------------------


def encode_waveform(payload: bytes, protocol_id: int = 0, volume: int = 20) -> bytes:
    """Encode `payload` into a waveform: raw float32 mono samples at 48kHz.

    Raises ValueError if `payload` is empty or longer than MAX_PAYLOAD
    bytes.
    """
    _check_payload_size(payload)
    return ggwave.encode(payload, protocolId=protocol_id, volume=volume)


class GgwaveDecoder:
    """Wraps a single ggwave decoder instance.

    Feed it raw sample blocks (as produced by `encode_waveform`, or read
    live from a microphone) one at a time; it returns a decoded payload
    once a full transmission has been heard, and None otherwise.
    """

    def __init__(self) -> None:
        self._instance = ggwave.init()
        self._closed = False

    def feed(self, sample_bytes: bytes) -> Optional[bytes]:
        """Feed one block of raw float32 sample bytes.

        Returns the decoded payload if this block completed a
        transmission, else None.
        """
        if self._closed:
            raise RuntimeError("GgwaveDecoder is closed")
        return ggwave.decode(self._instance, sample_bytes)

    def close(self) -> None:
        """Free the underlying ggwave instance. Safe to call more than once."""
        if not self._closed:
            self._closed = True
            ggwave.free(self._instance)

    def __del__(self) -> None:  # pragma: no cover - best-effort safety net
        try:
            self.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Real hardware backend.
# ---------------------------------------------------------------------------


class GgwaveAudio(AudioLayer):
    """The real audio backend: ggwave codec + sounddevice speaker/mic.

    Not unit-tested end-to-end (requires a working audio device); kept as
    thin as possible so the interesting logic lives in the pure codec
    helpers above, which are fully tested.
    """

    def __init__(self, config: Optional[AudioConfig] = None) -> None:
        self.config = config or AudioConfig()

        self._is_sending = threading.Event()

        self._decoder: Optional[GgwaveDecoder] = None
        self._input_stream = None
        self._on_payload: Optional[Callable[[bytes], None]] = None

        self._block_queue: "queue.Queue[bytes]" = queue.Queue()
        self._worker_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

        self._rms_lock = threading.Lock()
        self._rms_history: deque[tuple[float, float]] = deque()

    # -- AudioLayer interface -------------------------------------------------

    def send(self, payload: bytes) -> None:
        _check_payload_size(payload)

        import numpy as np
        import sounddevice as sd

        wav_bytes = encode_waveform(
            payload, protocol_id=self.config.protocol_id, volume=self.config.volume
        )
        samples = np.frombuffer(wav_bytes, dtype=np.float32)
        expected_duration_s = len(samples) / self.config.sample_rate

        logger.info(
            "[%.3f] send start: %d bytes, protocol=%d, expected_duration=%.2fs",
            time.time(),
            len(payload),
            self.config.protocol_id,
            expected_duration_s,
        )

        # Half-duplex: while our own speaker is transmitting, the listener
        # worker must discard mic input so we never decode our own output.
        self._is_sending.set()
        start = time.monotonic()
        try:
            sd.play(samples, samplerate=self.config.sample_rate, blocking=True)
        finally:
            self._is_sending.clear()
            elapsed = time.monotonic() - start
            logger.info(
                "[%.3f] send complete: %d bytes, protocol=%d, elapsed=%.2fs",
                time.time(),
                len(payload),
                self.config.protocol_id,
                elapsed,
            )

    def start_listening(self, on_payload: Callable[[bytes], None]) -> None:
        import sounddevice as sd

        if self._input_stream is not None:
            return  # already listening

        self._on_payload = on_payload
        self._decoder = GgwaveDecoder()
        self._stop_event.clear()

        def _callback(indata, frames, time_info, status) -> None:
            if status:
                logger.warning("input stream status: %s", status)
            self._block_queue.put(bytes(indata))

        self._input_stream = sd.InputStream(
            samplerate=self.config.sample_rate,
            channels=1,
            dtype="float32",
            blocksize=self.config.block_size,
            callback=_callback,
        )
        self._input_stream.start()

        self._worker_thread = threading.Thread(
            target=self._worker_loop, daemon=True, name="susurra-audio-worker"
        )
        self._worker_thread.start()

    def stop(self) -> None:
        self._stop_event.set()

        if self._input_stream is not None:
            self._input_stream.stop()
            self._input_stream.close()
            self._input_stream = None

        if self._worker_thread is not None:
            self._worker_thread.join(timeout=1.0)
            self._worker_thread = None

        if self._decoder is not None:
            self._decoder.close()
            self._decoder = None

        self._on_payload = None

    def is_channel_busy(self) -> bool:
        now = time.monotonic()
        cutoff = now - self.config.busy_window_s
        with self._rms_lock:
            return any(
                rms > self.config.busy_rms_threshold
                for ts, rms in self._rms_history
                if ts >= cutoff
            )

    # -- internals -------------------------------------------------------------

    def _worker_loop(self) -> None:
        import numpy as np

        while not self._stop_event.is_set():
            try:
                block = self._block_queue.get(timeout=0.1)
            except queue.Empty:
                continue

            samples = np.frombuffer(block, dtype=np.float32)
            rms = float(np.sqrt(np.mean(np.square(samples)))) if len(samples) else 0.0
            now = time.monotonic()
            with self._rms_lock:
                self._rms_history.append((now, rms))
                cutoff = now - self.config.busy_window_s
                while self._rms_history and self._rms_history[0][0] < cutoff:
                    self._rms_history.popleft()

            if self._is_sending.is_set():
                # Half-duplex: this is our own speaker output, discard it.
                continue

            decoder = self._decoder
            if decoder is None:
                continue
            decoded = decoder.feed(block)
            if decoded is not None:
                logger.info(
                    "[%.3f] decoded payload: %d bytes", time.time(), len(decoded)
                )
                on_payload = self._on_payload
                if on_payload is not None:
                    on_payload(decoded)
