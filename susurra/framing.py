"""Framing layer: chunking, reassembly, and selective-retransmission reliability
on top of the audio layer.

Nothing in this module talks to a soundcard or knows how a byte gets turned
into sound -- it only knows about `AudioLayer.send` / `start_listening` /
`is_channel_busy` (see `susurra/audio.py`). It is a test-harness-free module:
it must never import from `tests/`.

Wire format (7-byte header + body, one frame per audio transmission)::

    offset  size  field
    0       1     frame type: DATA=0x01, ACK=0x02, NACK=0x03
    1       2     msg_id, uint16 big-endian
    3       1     seq (0-based chunk index; 0 for ACK/NACK)
    4       1     total chunk count (0 for ACK/NACK)
    5       2     CRC-16/CCITT-FALSE over bytes 0-4 + body
    7       <=133 body

A message (arbitrary-length bytes, up to `max_chunks * chunk_payload_size`)
is split into DATA frames, sent back-to-back, then the sender waits for an
ACK or NACK frame carrying the same msg_id. NACK bodies list the missing/
corrupt chunk seq numbers so only those need retransmission.

Threading model
----------------
- The audio layer's background delivery thread is the *only* thread that
  ever touches inbound frames; it runs `FrameLink._on_frame` synchronously,
  which does the CRC check, routes DATA/ACK/NACK, updates assembly state,
  and (for DATA) may deliver a completed message via the user's
  `on_message` callback -- also on this thread, per the audio layer's own
  contract.
- A blocked `send_message` call learns about a matching ACK/NACK via a
  `queue.Queue` registered under its msg_id in `_pending_acks`; the
  delivery thread pushes onto that queue and moves on immediately (no
  blocking), so it can never be blocked by a slow sender.
- The receiver's per-message "gap timer" (NACK-if-nothing-arrived-in-a-
  while) is a `threading.Timer` that is cancelled and rescheduled every
  time a new chunk for that msg_id arrives -- an event-driven callback
  scheduled on its own thread, not a polling loop.
- `_channel_lock` serializes this endpoint's own physical transmissions
  (DATA rounds from `send_message`, and ACK/NACK from the receive path) so
  only one is ever in flight on our own speaker at a time.
  `_send_serialize_lock` is a separate, coarser lock held for the full
  duration of one `send_message` call, per the "only one outbound
  send_message at a time" requirement -- it does *not* block the receive
  thread from sending an ACK/NACK while a send_message is between rounds.

Known hazard: an `on_message` callback must not call `send_message`
*synchronously* on the same FrameLink whose delivery thread invoked it,
if it then expects to receive further frames (including its own ACK) --
that would block the one delivery thread that's supposed to deliver them,
deadlocking. Dispatch to another thread instead (see test 10).
"""

from __future__ import annotations

import logging
import queue
import random
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Optional

from susurra.audio import MAX_PAYLOAD, AudioLayer
from susurra.config import FramingConfig

logger = logging.getLogger("susurra.framing")

HEADER_STRUCT = struct.Struct(">BHBB")  # type, msg_id, seq, total
CRC_STRUCT = struct.Struct(">H")
HEADER_LEN = HEADER_STRUCT.size  # 5
FRAME_OVERHEAD = HEADER_LEN + CRC_STRUCT.size  # 7
MAX_MSG_ID = 0xFFFF

# chunk_payload_size (the DATA body) plus the 7-byte frame overhead must not
# exceed the audio layer's per-transmission cap: 140 - 7 = 133.
MAX_CHUNK_BODY = MAX_PAYLOAD - FRAME_OVERHEAD


class FrameType:
    DATA = 0x01
    ACK = 0x02
    NACK = 0x03


_TYPE_NAMES = {FrameType.DATA: "DATA", FrameType.ACK: "ACK", FrameType.NACK: "NACK"}


def _type_name(frame_type: int) -> str:
    return _TYPE_NAMES.get(frame_type, f"0x{frame_type:02x}")


class TransportError(Exception):
    """Raised by `send_message` when all retry rounds are exhausted."""


@dataclass(frozen=True)
class Frame:
    type: int
    msg_id: int
    seq: int
    total: int
    body: bytes


# ---------------------------------------------------------------------------
# CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF, no reflection, no xorout).
# ---------------------------------------------------------------------------


def crc16_ccitt_false(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc & 0xFFFF


# ---------------------------------------------------------------------------
# Pure pack/unpack helpers -- no I/O, fully unit-testable in isolation.
# ---------------------------------------------------------------------------


def pack_frame(frame_type: int, msg_id: int, seq: int, total: int, body: bytes = b"") -> bytes:
    header = HEADER_STRUCT.pack(frame_type, msg_id, seq, total)
    crc = crc16_ccitt_false(header + body)
    return header + CRC_STRUCT.pack(crc) + body


def unpack_frame(raw: bytes) -> Optional[Frame]:
    """Parse and CRC-validate a raw frame. Returns None if malformed/corrupt."""
    if len(raw) < FRAME_OVERHEAD:
        return None
    header = raw[:HEADER_LEN]
    (crc_received,) = CRC_STRUCT.unpack(raw[HEADER_LEN:FRAME_OVERHEAD])
    body = raw[FRAME_OVERHEAD:]
    if crc16_ccitt_false(header + body) != crc_received:
        return None
    frame_type, msg_id, seq, total = HEADER_STRUCT.unpack(header)
    return Frame(type=frame_type, msg_id=msg_id, seq=seq, total=total, body=body)


# ---------------------------------------------------------------------------
# Receiver-side partial-message assembly state.
# ---------------------------------------------------------------------------


@dataclass
class _PartialMessage:
    total: int
    chunks: dict = field(default_factory=dict)
    nack_rounds_sent: int = 0
    timer: Optional[threading.Timer] = None


class FrameLink:
    """Chunking/reassembly/retransmission layer on top of an `AudioLayer`."""

    def __init__(self, audio: AudioLayer, config: FramingConfig, name: str = "") -> None:
        if not (1 <= config.chunk_payload_size <= MAX_CHUNK_BODY):
            raise ValueError(
                f"chunk_payload_size must be in [1, {MAX_CHUNK_BODY}], "
                f"got {config.chunk_payload_size}"
            )
        if not (1 <= config.max_chunks <= 255):
            # The wire format's "total" field is a single byte.
            raise ValueError(f"max_chunks must be in [1, 255], got {config.max_chunks}")
        self.audio = audio
        self.config = config
        self.name = name

        self._on_message: Optional[Callable[[bytes, int], None]] = None

        # Sender side.
        self._send_serialize_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending_acks: dict[int, "queue.Queue"] = {}

        # Physical-channel access, shared by sends and ACK/NACK replies.
        self._channel_lock = threading.Lock()

        # Receiver side.
        self._partial_lock = threading.Lock()
        self._partial: dict[int, _PartialMessage] = {}
        self._completed_cache: "deque[int]" = deque(maxlen=config.completed_cache_size)

        self._started = threading.Event()
        self._stopped = threading.Event()

    # -- lifecycle ------------------------------------------------------------

    def start(self, on_message: Callable[[bytes, int], None]) -> None:
        self._on_message = on_message
        self.audio.start_listening(self._on_frame)
        self._started.set()

    def stop(self) -> None:
        if self._stopped.is_set():
            return
        self._stopped.set()
        with self._partial_lock:
            for partial in self._partial.values():
                if partial.timer is not None:
                    partial.timer.cancel()
            self._partial.clear()
        self.audio.stop()

    # -- sender -----------------------------------------------------------------

    def send_message(self, payload: bytes, msg_id: Optional[int] = None) -> int:
        # ACK/NACK reception rides on the audio listener registered by
        # start(); without it every round would silently time out and the
        # caller would get a TransportError only after
        # retry_rounds * ack_timeout_s. Fail fast and clearly instead.
        if not self._started.is_set():
            raise RuntimeError(
                "FrameLink.send_message called before start(); the link cannot "
                "receive ACK/NACK frames until start() registers the audio listener"
            )
        if self._stopped.is_set():
            raise RuntimeError("FrameLink.send_message called after stop()")

        if not payload:
            raise ValueError("payload must not be empty")

        chunk_size = self.config.chunk_payload_size
        total = (len(payload) + chunk_size - 1) // chunk_size
        if total > self.config.max_chunks:
            raise ValueError(
                f"payload of {len(payload)} bytes needs {total} chunks, "
                f"exceeds max_chunks={self.config.max_chunks}"
            )

        if msg_id is None:
            msg_id = random.randrange(0, MAX_MSG_ID + 1)
        elif not (0 <= msg_id <= MAX_MSG_ID):
            raise ValueError(f"msg_id must fit in uint16, got {msg_id}")

        chunks = [payload[i * chunk_size : (i + 1) * chunk_size] for i in range(total)]

        with self._send_serialize_lock:
            ack_queue: "queue.Queue" = queue.Queue()
            with self._pending_lock:
                self._pending_acks[msg_id] = ack_queue
            try:
                return self._send_with_retries(msg_id, total, chunks, ack_queue)
            finally:
                with self._pending_lock:
                    self._pending_acks.pop(msg_id, None)

    def _send_with_retries(
        self, msg_id: int, total: int, chunks: list, ack_queue: "queue.Queue"
    ) -> int:
        seqs_to_send = list(range(total))
        attempt = 0
        while True:
            frames = [
                pack_frame(FrameType.DATA, msg_id, seq, total, chunks[seq])
                for seq in seqs_to_send
            ]
            logger.info(
                "[%s] msg_id=%d: transmitting seqs=%s of %d total (attempt %d)",
                self.name,
                msg_id,
                seqs_to_send,
                total,
                attempt,
            )
            self._transmit_round(frames)

            try:
                kind, data = ack_queue.get(timeout=self.config.ack_timeout_s)
            except queue.Empty:
                kind, data = None, None

            if kind == "ACK":
                logger.info("[%s] msg_id=%d: ACKed, delivery complete", self.name, msg_id)
                return msg_id

            attempt += 1
            if attempt > self.config.retry_rounds:
                logger.warning(
                    "[%s] msg_id=%d: exhausted %d retry rounds, giving up",
                    self.name,
                    msg_id,
                    self.config.retry_rounds,
                )
                raise TransportError(
                    f"failed to deliver msg_id={msg_id} after "
                    f"{self.config.retry_rounds} retry rounds"
                )

            if kind == "NACK":
                seqs_to_send = sorted(data)
                logger.info(
                    "[%s] msg_id=%d: NACKed, missing=%s; retry round %d",
                    self.name,
                    msg_id,
                    seqs_to_send,
                    attempt,
                )
            else:
                seqs_to_send = list(range(total))
                logger.info(
                    "[%s] msg_id=%d: ACK timeout; retransmitting all %d chunks; retry round %d",
                    self.name,
                    msg_id,
                    total,
                    attempt,
                )

    # -- receiver -----------------------------------------------------------------

    def _on_frame(self, raw: bytes) -> None:
        frame = unpack_frame(raw)
        if frame is None:
            logger.warning(
                "[%s] discarding malformed/CRC-failed frame (%d bytes)", self.name, len(raw)
            )
            return

        logger.info(
            "[%s] received %s msg_id=%d seq=%d total=%d (%d body bytes)",
            self.name,
            _type_name(frame.type),
            frame.msg_id,
            frame.seq,
            frame.total,
            len(frame.body),
        )

        if frame.type == FrameType.DATA:
            self._handle_data(frame)
        elif frame.type == FrameType.ACK:
            self._resolve_pending(frame.msg_id, "ACK", None)
        elif frame.type == FrameType.NACK:
            self._resolve_pending(frame.msg_id, "NACK", list(frame.body))
        else:
            logger.warning(
                "[%s] discarding frame with unknown type 0x%02x", self.name, frame.type
            )

    def _resolve_pending(self, msg_id: int, kind: str, data) -> None:
        with self._pending_lock:
            q = self._pending_acks.get(msg_id)
        if q is None:
            logger.info(
                "[%s] %s for msg_id=%d has no matching pending send; ignoring",
                self.name,
                kind,
                msg_id,
            )
            return
        q.put((kind, data))

    def _handle_data(self, frame: Frame) -> None:
        msg_id, seq, total, body = frame.msg_id, frame.seq, frame.total, frame.body

        with self._partial_lock:
            if msg_id in self._completed_cache:
                already_done = True
            else:
                already_done = False
        if already_done:
            logger.info(
                "[%s] DATA for already-completed msg_id=%d; re-sending ACK, not redelivering",
                self.name,
                msg_id,
            )
            self._send_ack(msg_id)
            return

        if total == 0 or total > self.config.max_chunks or seq >= total:
            logger.warning(
                "[%s] discarding invalid DATA frame msg_id=%d seq=%d total=%d (max_chunks=%d)",
                self.name,
                msg_id,
                seq,
                total,
                self.config.max_chunks,
            )
            with self._partial_lock:
                partial = self._partial.pop(msg_id, None)
            if partial is not None and partial.timer is not None:
                partial.timer.cancel()
            return

        deliver_payload: Optional[bytes] = None
        with self._partial_lock:
            partial = self._partial.get(msg_id)
            if partial is None:
                if len(self._partial) >= self.config.max_partial_messages:
                    # Unkeyed CRC means anyone can mint valid-looking DATA
                    # frames for arbitrary distinct msg_ids; evict the
                    # oldest partial (cancel its timer) rather than let the
                    # table grow without bound, so attacker noise can't
                    # starve a slow legitimate message by exhausting memory
                    # or leaking Timers.
                    oldest_msg_id, oldest_partial = next(iter(self._partial.items()))
                    if oldest_partial.timer is not None:
                        oldest_partial.timer.cancel()
                    del self._partial[oldest_msg_id]
                    logger.warning(
                        "[%s] max_partial_messages=%d reached; evicted oldest "
                        "partial msg_id=%d to admit msg_id=%d",
                        self.name,
                        self.config.max_partial_messages,
                        oldest_msg_id,
                        msg_id,
                    )
                partial = _PartialMessage(total=total)
                self._partial[msg_id] = partial
            elif partial.total != total:
                logger.warning(
                    "[%s] inconsistent total for msg_id=%d (had %d, now %d); "
                    "dropping partial message",
                    self.name,
                    msg_id,
                    partial.total,
                    total,
                )
                if partial.timer is not None:
                    partial.timer.cancel()
                del self._partial[msg_id]
                return

            if seq in partial.chunks:
                logger.info(
                    "[%s] duplicate DATA msg_id=%d seq=%d ignored", self.name, msg_id, seq
                )
            else:
                partial.chunks[seq] = body

            partial.nack_rounds_sent = 0
            if partial.timer is not None:
                partial.timer.cancel()
                partial.timer = None

            if len(partial.chunks) == total:
                deliver_payload = b"".join(partial.chunks[i] for i in range(total))
                del self._partial[msg_id]
            else:
                timer = threading.Timer(
                    self.config.chunk_gap_timeout_s, self._on_gap_timeout, args=(msg_id,)
                )
                timer.daemon = True
                partial.timer = timer
                timer.start()

        if deliver_payload is not None:
            with self._partial_lock:
                self._completed_cache.append(msg_id)
            logger.info(
                "[%s] msg_id=%d complete (%d bytes across %d chunks); delivering",
                self.name,
                msg_id,
                len(deliver_payload),
                total,
            )
            on_message = self._on_message
            if on_message is not None:
                try:
                    on_message(deliver_payload, msg_id)
                except Exception:
                    logger.exception(
                        "[%s] on_message callback raised for msg_id=%d", self.name, msg_id
                    )
            self._send_ack(msg_id)

    def _on_gap_timeout(self, msg_id: int) -> None:
        missing: list
        give_up = False
        round_num = 0
        with self._partial_lock:
            partial = self._partial.get(msg_id)
            if partial is None:
                return  # completed or discarded in the meantime
            missing = sorted(set(range(partial.total)) - set(partial.chunks.keys()))
            if not missing:
                return  # shouldn't happen, but nothing to do
            partial.nack_rounds_sent += 1
            round_num = partial.nack_rounds_sent
            if round_num > self.config.retry_rounds:
                give_up = True
                del self._partial[msg_id]
            else:
                timer = threading.Timer(
                    self.config.chunk_gap_timeout_s, self._on_gap_timeout, args=(msg_id,)
                )
                timer.daemon = True
                partial.timer = timer
                timer.start()

        if give_up:
            logger.warning(
                "[%s] giving up on msg_id=%d after %d unanswered NACKs; missing=%s",
                self.name,
                msg_id,
                self.config.retry_rounds,
                missing,
            )
            return

        logger.info(
            "[%s] gap timeout for msg_id=%d; sending NACK for missing seqs=%s (round %d)",
            self.name,
            msg_id,
            missing,
            round_num,
        )
        self._send_nack(msg_id, missing)

    def _send_ack(self, msg_id: int) -> None:
        frame = pack_frame(FrameType.ACK, msg_id, 0, 0, b"")
        self._transmit_single(frame)
        logger.info("[%s] sent ACK msg_id=%d", self.name, msg_id)

    def _send_nack(self, msg_id: int, missing_seqs: list) -> None:
        body = bytes(missing_seqs)
        frame = pack_frame(FrameType.NACK, msg_id, 0, 0, body)
        self._transmit_single(frame)
        logger.info("[%s] sent NACK msg_id=%d missing=%s", self.name, msg_id, missing_seqs)

    # -- physical channel access --------------------------------------------------

    def _await_clear_channel(self) -> None:
        while self.audio.is_channel_busy():
            time.sleep(0.02)
        backoff = random.uniform(self.config.backoff_min_s, self.config.backoff_max_s)
        if backoff > 0:
            time.sleep(backoff)

    def _transmit_round(self, frames: list) -> None:
        with self._channel_lock:
            self._await_clear_channel()
            for f in frames:
                self.audio.send(f)

    def _transmit_single(self, frame: bytes) -> None:
        with self._channel_lock:
            self._await_clear_channel()
            self.audio.send(frame)
