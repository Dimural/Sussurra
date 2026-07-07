"""Tests for the framing/reliability layer.

Runs entirely against the in-memory fake audio pair (tests/fakes.py); real
acoustic timing is never exercised here. Timeouts are kept tiny so the whole
suite stays fast.
"""

from __future__ import annotations

import struct
import threading
import time
from typing import Callable, Optional

import pytest

from susurra.audio import AudioLayer
from susurra.config import FramingConfig
from susurra.framing import (
    FrameLink,
    FrameType,
    TransportError,
    crc16_ccitt_false,
    pack_frame,
    unpack_frame,
)
from tests.fakes import FakeAudioLayer, make_fake_audio_pair

FAST_CONFIG = FramingConfig(
    chunk_payload_size=100,
    max_chunks=20,
    ack_timeout_s=0.3,
    chunk_gap_timeout_s=0.15,
    retry_rounds=3,
    backoff_min_s=0.0,
    backoff_max_s=0.01,
    completed_cache_size=8,
)


def fast_config(**overrides) -> FramingConfig:
    fields = dict(
        chunk_payload_size=FAST_CONFIG.chunk_payload_size,
        max_chunks=FAST_CONFIG.max_chunks,
        ack_timeout_s=FAST_CONFIG.ack_timeout_s,
        chunk_gap_timeout_s=FAST_CONFIG.chunk_gap_timeout_s,
        retry_rounds=FAST_CONFIG.retry_rounds,
        backoff_min_s=FAST_CONFIG.backoff_min_s,
        backoff_max_s=FAST_CONFIG.backoff_max_s,
        completed_cache_size=FAST_CONFIG.completed_cache_size,
    )
    fields.update(overrides)
    return FramingConfig(**fields)


# ---------------------------------------------------------------------------
# Test-only fault injection wrapper (never imported by susurra/framing.py).
# ---------------------------------------------------------------------------


class FaultInjectingAudioLayer(AudioLayer):
    """Wraps a FakeAudioLayer to deterministically fault specific outbound
    transmissions, identified by a predicate over the frame's parsed
    (type, seq) fields and how many times a matching frame has been seen.

    `fault_fn(frame_type, seq, occurrence_index) -> "pass" | "drop" | "corrupt"`
    """

    def __init__(self, inner: FakeAudioLayer, fault_fn: Callable[[int, int, int], str]):
        self._inner = inner
        self._fault_fn = fault_fn
        self._occurrences: dict[tuple, int] = {}

    def send(self, payload: bytes) -> None:
        frame_type = payload[0]
        seq = payload[3]
        key = (frame_type, seq)
        occurrence = self._occurrences.get(key, 0)
        self._occurrences[key] = occurrence + 1

        action = self._fault_fn(frame_type, seq, occurrence)
        if action == "drop":
            self._inner.sent_log.append(payload)  # still record the attempt
            return
        if action == "corrupt":
            mutated = bytearray(payload)
            mutated[-1] ^= 0xFF  # flip last body byte -> CRC mismatch
            self._inner.send(bytes(mutated))
            return
        self._inner.send(payload)

    def start_listening(self, on_payload: Callable[[bytes], None]) -> None:
        self._inner.start_listening(on_payload)

    def stop(self) -> None:
        self._inner.stop()

    def is_channel_busy(self) -> bool:
        return self._inner.is_channel_busy()


def once(target_type: int, target_seq: int, action: str):
    """fault_fn that applies `action` only the first time (type, seq) is seen."""

    def fault_fn(frame_type: int, seq: int, occurrence: int) -> str:
        if frame_type == target_type and seq == target_seq and occurrence == 0:
            return action
        return "pass"

    return fault_fn


# ---------------------------------------------------------------------------
# 1. Frame pack/unpack round trip; CRC rejects a flipped byte.
# ---------------------------------------------------------------------------


def test_crc16_known_vector():
    # CRC-16/CCITT-FALSE("123456789") == 0x29B1, a widely used test vector.
    assert crc16_ccitt_false(b"123456789") == 0x29B1


def test_pack_unpack_round_trip_data():
    frame = pack_frame(FrameType.DATA, msg_id=0x1234, seq=2, total=5, body=b"hello")
    parsed = unpack_frame(frame)
    assert parsed is not None
    assert parsed.type == FrameType.DATA
    assert parsed.msg_id == 0x1234
    assert parsed.seq == 2
    assert parsed.total == 5
    assert parsed.body == b"hello"


def test_pack_unpack_round_trip_ack_nack():
    ack = pack_frame(FrameType.ACK, msg_id=7, seq=0, total=0, body=b"")
    parsed_ack = unpack_frame(ack)
    assert parsed_ack.type == FrameType.ACK
    assert parsed_ack.body == b""

    nack = pack_frame(FrameType.NACK, msg_id=7, seq=0, total=0, body=bytes([1, 3]))
    parsed_nack = unpack_frame(nack)
    assert parsed_nack.type == FrameType.NACK
    assert list(parsed_nack.body) == [1, 3]


def test_unpack_rejects_flipped_byte():
    frame = bytearray(pack_frame(FrameType.DATA, msg_id=1, seq=0, total=1, body=b"x"))
    frame[-1] ^= 0xFF  # flip a body byte
    assert unpack_frame(bytes(frame)) is None


def test_unpack_rejects_too_short_frame():
    assert unpack_frame(b"\x01\x00") is None


# ---------------------------------------------------------------------------
# 2. Single-chunk message round trip.
# ---------------------------------------------------------------------------


def test_single_chunk_round_trip():
    a_audio, b_audio = make_fake_audio_pair()
    a = FrameLink(a_audio, fast_config(), name="a")
    b = FrameLink(b_audio, fast_config(), name="b")
    received = []
    got = threading.Event()

    def on_b_message(payload: bytes, msg_id: int) -> None:
        received.append((payload, msg_id))
        got.set()

    a.start(lambda payload, msg_id: None)
    b.start(on_b_message)
    try:
        returned_id = a.send_message(b"hello world")
        assert got.wait(timeout=2.0)
        assert received == [(b"hello world", returned_id)]
    finally:
        a.stop()
        b.stop()


# ---------------------------------------------------------------------------
# 3. Multi-chunk message (task's exit criterion: >140-byte message, chunked).
# ---------------------------------------------------------------------------


def test_multi_chunk_message_round_trip():
    a_audio, b_audio = make_fake_audio_pair()
    cfg = fast_config(chunk_payload_size=100)
    a = FrameLink(a_audio, cfg, name="a")
    b = FrameLink(b_audio, cfg, name="b")
    received = []
    got = threading.Event()

    def on_b_message(payload: bytes, msg_id: int) -> None:
        received.append((payload, msg_id))
        got.set()

    a.start(lambda payload, msg_id: None)
    b.start(on_b_message)
    payload = bytes((i * 7 + 3) % 256 for i in range(300))  # -> 3 chunks of 100
    try:
        returned_id = a.send_message(payload)
        assert got.wait(timeout=2.0)
        assert received == [(payload, returned_id)]
        assert len(a_audio.sent_log) == 3 + 0  # 3 DATA chunks sent (ACK arrives on b_audio)
    finally:
        a.stop()
        b.stop()


# ---------------------------------------------------------------------------
# 4. Corrupted chunk -> receiver NACKs the right seq -> sender retransmits only
#    that seq -> message delivered, single delivery.
# ---------------------------------------------------------------------------


def test_corrupted_chunk_triggers_targeted_nack_and_recovers():
    a_audio, b_audio = make_fake_audio_pair()
    a_wrapped = FaultInjectingAudioLayer(a_audio, once(FrameType.DATA, target_seq=1, action="corrupt"))
    cfg = fast_config(chunk_payload_size=10)
    a = FrameLink(a_wrapped, cfg, name="a")
    b = FrameLink(b_audio, cfg, name="b")
    received = []
    got = threading.Event()

    def on_b_message(payload: bytes, msg_id: int) -> None:
        received.append((payload, msg_id))
        got.set()

    a.start(lambda payload, msg_id: None)
    b.start(on_b_message)
    payload = bytes(range(25))  # -> 3 chunks (10, 10, 5); seq=1 gets corrupted once
    try:
        returned_id = a.send_message(payload)
        assert got.wait(timeout=2.0)
        assert received == [(payload, returned_id)]
        time.sleep(0.2)
        assert len(received) == 1  # no duplicate delivery
    finally:
        a.stop()
        b.stop()


# ---------------------------------------------------------------------------
# 5. Dropped chunk -> gap timeout -> NACK -> recovery.
# ---------------------------------------------------------------------------


def test_dropped_chunk_recovers_via_gap_timeout_nack():
    a_audio, b_audio = make_fake_audio_pair()
    a_wrapped = FaultInjectingAudioLayer(a_audio, once(FrameType.DATA, target_seq=1, action="drop"))
    cfg = fast_config(chunk_payload_size=10, ack_timeout_s=5.0)  # ack_timeout long: gap timer should win
    a = FrameLink(a_wrapped, cfg, name="a")
    b = FrameLink(b_audio, cfg, name="b")
    received = []
    got = threading.Event()

    def on_b_message(payload: bytes, msg_id: int) -> None:
        received.append((payload, msg_id))
        got.set()

    a.start(lambda payload, msg_id: None)
    b.start(on_b_message)
    payload = bytes(range(25))
    try:
        returned_id = a.send_message(payload)
        assert got.wait(timeout=3.0)
        assert received == [(payload, returned_id)]
    finally:
        a.stop()
        b.stop()


# ---------------------------------------------------------------------------
# 6. Lost ACK -> sender times out and retransmits -> receiver re-ACKs from
#    completed cache -> exactly one delivery, sender returns success.
# ---------------------------------------------------------------------------


def test_lost_ack_recovers_via_completed_cache_reack():
    a_audio, b_audio = make_fake_audio_pair()
    b_wrapped = FaultInjectingAudioLayer(b_audio, once(FrameType.ACK, target_seq=0, action="drop"))
    cfg = fast_config()
    a = FrameLink(a_audio, cfg, name="a")
    b = FrameLink(b_wrapped, cfg, name="b")
    received = []

    def on_b_message(payload: bytes, msg_id: int) -> None:
        received.append((payload, msg_id))

    a.start(lambda payload, msg_id: None)
    b.start(on_b_message)
    try:
        returned_id = a.send_message(b"hello")
        time.sleep(0.3)  # let any spurious duplicate delivery show up
        assert received == [(b"hello", returned_id)]
    finally:
        a.stop()
        b.stop()


# ---------------------------------------------------------------------------
# 7. Retry exhaustion -> TransportError.
# ---------------------------------------------------------------------------


def test_retry_exhaustion_raises_transport_error():
    a_audio, b_audio = make_fake_audio_pair(drop_rate=1.0)
    cfg = fast_config(ack_timeout_s=0.05, retry_rounds=2)
    a = FrameLink(a_audio, cfg, name="a")
    b = FrameLink(b_audio, cfg, name="b")
    a.start(lambda payload, msg_id: None)
    b.start(lambda payload, msg_id: None)
    try:
        with pytest.raises(TransportError):
            a.send_message(b"never arrives")
    finally:
        a.stop()
        b.stop()


# ---------------------------------------------------------------------------
# 8. Inbound message claiming total > max_chunks is never assembled/delivered.
# ---------------------------------------------------------------------------


def test_oversized_total_claim_is_rejected():
    a_audio, b_audio = make_fake_audio_pair()
    cfg = fast_config(max_chunks=20)
    b = FrameLink(b_audio, cfg, name="b")
    received = []
    b.start(lambda payload, msg_id: received.append((payload, msg_id)))
    try:
        bad_frame = pack_frame(FrameType.DATA, msg_id=99, seq=0, total=200, body=b"x")
        a_audio.send(bad_frame)
        time.sleep(0.2)
        assert received == []
        with b._partial_lock:
            assert 99 not in b._partial
    finally:
        a_audio.stop()
        b.stop()


# ---------------------------------------------------------------------------
# 9. Oversized/empty outbound payload -> ValueError with no transmission.
# ---------------------------------------------------------------------------


def test_empty_payload_raises_value_error_no_transmission():
    a_audio, b_audio = make_fake_audio_pair()
    a = FrameLink(a_audio, fast_config(), name="a")
    a.start(lambda payload, msg_id: None)
    try:
        with pytest.raises(ValueError):
            a.send_message(b"")
        assert a_audio.sent_log == []
    finally:
        a.stop()
        b_audio.stop()


def test_oversized_payload_raises_value_error_no_transmission():
    a_audio, b_audio = make_fake_audio_pair()
    cfg = fast_config(chunk_payload_size=100, max_chunks=2)  # max 200 bytes
    a = FrameLink(a_audio, cfg, name="a")
    a.start(lambda payload, msg_id: None)
    try:
        with pytest.raises(ValueError):
            a.send_message(bytes(500))
        assert a_audio.sent_log == []
    finally:
        a.stop()
        b_audio.stop()


def test_send_message_before_start_raises_runtime_error_no_transmission():
    a_audio, b_audio = make_fake_audio_pair()
    a = FrameLink(a_audio, fast_config(), name="a")
    try:
        start = time.monotonic()
        with pytest.raises(RuntimeError, match="before start"):
            a.send_message(b"hello")
        # Fails fast: no ack_timeout_s wait, and nothing hit the air.
        assert time.monotonic() - start < 0.1
        assert a_audio.sent_log == []
    finally:
        a.stop()
        b_audio.stop()


def test_send_message_after_stop_raises_runtime_error_no_transmission():
    a_audio, b_audio = make_fake_audio_pair()
    a = FrameLink(a_audio, fast_config(), name="a")
    a.start(lambda payload, msg_id: None)
    a.stop()
    try:
        with pytest.raises(RuntimeError, match="after stop"):
            a.send_message(b"hello")
        assert a_audio.sent_log == []
    finally:
        a.stop()  # idempotent
        b_audio.stop()


# ---------------------------------------------------------------------------
# 10. Bidirectional: A sends request to B, B sends a response back to A.
# ---------------------------------------------------------------------------


def test_bidirectional_request_response():
    a_audio, b_audio = make_fake_audio_pair()
    cfg = fast_config()
    a = FrameLink(a_audio, cfg, name="a")
    b = FrameLink(b_audio, cfg, name="b")

    a_received = []
    b_received = []
    a_got = threading.Event()
    b_got = threading.Event()

    def on_a_message(payload: bytes, msg_id: int) -> None:
        a_received.append((payload, msg_id))
        a_got.set()

    def on_b_message(payload: bytes, msg_id: int) -> None:
        b_received.append((payload, msg_id))
        b_got.set()
        # Dispatch the response on a separate thread: calling send_message
        # synchronously here would block this delivery thread, which is the
        # same thread that must later deliver the ACK for that very send.
        threading.Thread(
            target=lambda: b.send_message(b"response-payload"), daemon=True
        ).start()

    a.start(on_a_message)
    b.start(on_b_message)
    try:
        req_id = a.send_message(b"request-payload")
        assert b_got.wait(timeout=2.0)
        assert b_received == [(b"request-payload", req_id)]
        assert a_got.wait(timeout=2.0)
        assert len(a_received) == 1
        assert a_received[0][0] == b"response-payload"
    finally:
        a.stop()
        b.stop()


# ---------------------------------------------------------------------------
# 11. Duplicate DATA chunks (same seq twice) -> single clean delivery.
# ---------------------------------------------------------------------------


def test_duplicate_data_chunk_before_completion_is_ignored():
    a_audio, b_audio = make_fake_audio_pair()
    cfg = fast_config(chunk_payload_size=10)
    b = FrameLink(b_audio, cfg, name="b")
    received = []
    got = threading.Event()

    def on_b_message(payload: bytes, msg_id: int) -> None:
        received.append((payload, msg_id))
        got.set()

    b.start(on_b_message)
    payload = bytes(range(15))  # 2 chunks: seq0 (10 bytes), seq1 (5 bytes)
    try:
        seq0 = pack_frame(FrameType.DATA, msg_id=42, seq=0, total=2, body=payload[:10])
        seq1 = pack_frame(FrameType.DATA, msg_id=42, seq=1, total=2, body=payload[10:])
        a_audio.send(seq0)
        a_audio.send(seq0)  # duplicate before completion
        a_audio.send(seq1)
        assert got.wait(timeout=2.0)
        time.sleep(0.2)
        assert received == [(payload, 42)]
    finally:
        a_audio.stop()
        b.stop()


def test_duplicate_data_chunk_after_completion_reacks_no_redeliver():
    a_audio, b_audio = make_fake_audio_pair()
    cfg = fast_config()
    b = FrameLink(b_audio, cfg, name="b")
    received = []
    got = threading.Event()

    def on_b_message(payload: bytes, msg_id: int) -> None:
        received.append((payload, msg_id))
        got.set()

    b.start(on_b_message)
    try:
        frame = pack_frame(FrameType.DATA, msg_id=77, seq=0, total=1, body=b"once")
        a_audio.send(frame)
        assert got.wait(timeout=2.0)
        a_audio.send(frame)  # duplicate, arrives after msg_id is in completed cache
        time.sleep(0.2)
        assert received == [(b"once", 77)]
    finally:
        a_audio.stop()
        b.stop()


# ---------------------------------------------------------------------------
# 12. End-to-end resilience under randomized corruption.
# ---------------------------------------------------------------------------


def test_end_to_end_resilience_under_corruption():
    # seed chosen (by trial) so corrupt_rate=0.15 actually flips bytes across
    # this run's DATA/ACK/NACK traffic, and delivery still succeeds within
    # retry_rounds.
    a_audio, b_audio = make_fake_audio_pair(corrupt_rate=0.15, seed=12345)
    cfg = fast_config(chunk_payload_size=100, ack_timeout_s=0.3, chunk_gap_timeout_s=0.15, retry_rounds=6)
    a = FrameLink(a_audio, cfg, name="a")
    b = FrameLink(b_audio, cfg, name="b")
    received = []
    got = threading.Event()

    def on_b_message(payload: bytes, msg_id: int) -> None:
        received.append((payload, msg_id))
        got.set()

    a.start(lambda payload, msg_id: None)
    b.start(on_b_message)
    payload = bytes((i * 13 + 1) % 256 for i in range(400))
    try:
        returned_id = a.send_message(payload)
        assert got.wait(timeout=5.0)
        assert received == [(payload, returned_id)]
    finally:
        a.stop()
        b.stop()


# ---------------------------------------------------------------------------
# 13. Concurrent partial messages are capped (max_partial_messages) -- forged
#     DATA frames with distinct msg_ids can't grow _partial (and its Timers)
#     without bound.
# ---------------------------------------------------------------------------


def test_partial_messages_capped_and_oldest_evicted_no_timer_leak():
    def live_timer_count() -> int:
        return sum(1 for t in threading.enumerate() if isinstance(t, threading.Timer) and t.is_alive())

    a_audio, b_audio = make_fake_audio_pair()
    cap = 4
    cfg = fast_config(max_partial_messages=cap)
    b = FrameLink(b_audio, cfg, name="b")
    b.start(lambda payload, msg_id: None)
    baseline_timers = live_timer_count()
    try:
        # Feed far more distinct forged msg_ids (each a lone chunk of a
        # 2-chunk message, so none ever completes/deletes itself) than the
        # cap -- models an attacker minting valid-CRC DATA frames with
        # arbitrary msg_ids, since the CRC is unkeyed.
        num_forged = cap * 5
        for msg_id in range(num_forged):
            frame = pack_frame(FrameType.DATA, msg_id=msg_id, seq=0, total=2, body=b"x")
            a_audio.send(frame)
        time.sleep(0.3)

        with b._partial_lock:
            assert len(b._partial) <= cap
            # The most recently admitted msg_ids should have survived;
            # the earliest ones should have been evicted (oldest-first).
            assert (num_forged - 1) in b._partial
            assert 0 not in b._partial

        # No leaked Timers from evicted partials: at most `cap` new Timer
        # threads should be alive beyond whatever baseline existed already
        # (evicted partials' timers were cancelled, not just forgotten).
        assert live_timer_count() - baseline_timers <= cap
    finally:
        a_audio.stop()
        b.stop()
