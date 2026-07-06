"""Tests for the audio layer.

These tests exercise only the pure codec helpers (encode_waveform /
GgwaveDecoder) and the in-memory FakeAudioLayer. No test in this file may
open a real audio device.
"""

from __future__ import annotations

import threading
import time

import pytest

from susurra.audio import MAX_PAYLOAD, GgwaveDecoder, encode_waveform
from tests.fakes import make_fake_audio_pair

DECODE_BLOCK_BYTES = 4096  # 1024 float32 samples per feed, per the ggwave API


def _decode_full(wav: bytes) -> bytes | None:
    """Feed an entire encoded waveform through a fresh decoder, block by block."""
    decoder = GgwaveDecoder()
    result = None
    try:
        for i in range(0, len(wav), DECODE_BLOCK_BYTES):
            r = decoder.feed(wav[i : i + DECODE_BLOCK_BYTES])
            if r is not None:
                result = r
    finally:
        decoder.close()
    return result


# ---------------------------------------------------------------------------
# Codec round trip
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", [1, 40, 100, 140])
def test_codec_round_trip_various_sizes(size):
    payload = bytes((i * 37 + 5) % 256 for i in range(size))
    wav = encode_waveform(payload)
    assert _decode_full(wav) == payload


def test_codec_round_trip_full_byte_range_binary():
    payload = bytes(range(140))
    wav = encode_waveform(payload)
    assert _decode_full(wav) == payload


def test_encode_waveform_rejects_empty_payload():
    with pytest.raises(ValueError):
        encode_waveform(b"")


def test_encode_waveform_rejects_oversized_payload():
    with pytest.raises(ValueError):
        encode_waveform(bytes(MAX_PAYLOAD + 1))


def test_encode_waveform_accepts_max_payload():
    payload = bytes(range(MAX_PAYLOAD))
    wav = encode_waveform(payload)
    assert isinstance(wav, bytes)
    assert len(wav) > 0


def test_decoder_returns_none_for_silence():
    decoder = GgwaveDecoder()
    try:
        silence = b"\x00" * DECODE_BLOCK_BYTES  # 1024 float32 samples of 0.0
        assert decoder.feed(silence) is None
    finally:
        decoder.close()


def test_decoder_close_is_idempotent():
    decoder = GgwaveDecoder()
    decoder.close()
    decoder.close()  # must not raise


# ---------------------------------------------------------------------------
# Fake audio pair
# ---------------------------------------------------------------------------


def test_fake_pair_delivers_payload_exactly_once():
    a, b = make_fake_audio_pair()
    received: list[bytes] = []
    event = threading.Event()

    def on_payload(payload: bytes) -> None:
        received.append(payload)
        event.set()

    b.start_listening(on_payload)
    try:
        a.send(b"hello")
        assert event.wait(timeout=2.0), "payload was never delivered"
        time.sleep(0.05)  # give any spurious duplicate delivery a chance to arrive
        assert received == [b"hello"]
        assert a.sent_log == [b"hello"]
    finally:
        a.stop()
        b.stop()


def test_fake_pair_drop_rate_one_delivers_nothing():
    a, b = make_fake_audio_pair(drop_rate=1.0)
    received: list[bytes] = []
    b.start_listening(received.append)
    try:
        a.send(b"hello")
        time.sleep(0.2)
        assert received == []
        assert a.sent_log == [b"hello"]  # sent_log still records the attempt
    finally:
        a.stop()
        b.stop()


def test_fake_pair_corrupt_rate_one_flips_one_byte():
    a, b = make_fake_audio_pair(corrupt_rate=1.0)
    received: list[bytes] = []
    event = threading.Event()

    def on_payload(payload: bytes) -> None:
        received.append(payload)
        event.set()

    b.start_listening(on_payload)
    payload = b"hello world"
    try:
        a.send(payload)
        assert event.wait(timeout=2.0), "payload was never delivered"
        assert len(received) == 1
        assert len(received[0]) == len(payload)
        assert received[0] != payload
    finally:
        a.stop()
        b.stop()


def test_fake_pair_same_seed_is_deterministic():
    def run(seed: int) -> list[bytes]:
        a, b = make_fake_audio_pair(drop_rate=0.3, corrupt_rate=0.3, seed=seed)
        received: list[bytes] = []
        lock = threading.Lock()

        def on_payload(payload: bytes) -> None:
            with lock:
                received.append(payload)

        b.start_listening(on_payload)
        try:
            for i in range(30):
                a.send(bytes([i % 256]) * 5)
            time.sleep(0.3)
        finally:
            a.stop()
            b.stop()
        return received

    assert run(123) == run(123)


def test_fake_audio_layer_rejects_empty_and_oversized_payloads():
    a, b = make_fake_audio_pair()
    try:
        with pytest.raises(ValueError):
            a.send(b"")
        with pytest.raises(ValueError):
            a.send(bytes(MAX_PAYLOAD + 1))
    finally:
        a.stop()
        b.stop()


def test_fake_audio_layer_is_channel_busy_is_always_false():
    a, b = make_fake_audio_pair()
    try:
        assert a.is_channel_busy() is False
        assert b.is_channel_busy() is False
    finally:
        a.stop()
        b.stop()
