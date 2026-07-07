"""Tests for the security layer: HMAC authentication + replay protection.

Pure-helper tests exercise `seal`/`open_envelope`/`derive_key` directly, no
link involved. The adversarial channel tests run two real `SecureChannel`s
over `make_fake_audio_pair` (tests/fakes.py) with real `FrameLink`s
underneath -- attacks are staged as real captured/forged/tampered envelopes
pushed through real framing (chunking, CRC, ACK/NACK, dedup cache), never as
shortcuts that skip the wire.
"""

from __future__ import annotations

import random
import threading
import time

import pytest

from susurra.audio import AudioLayer
from susurra.config import FramingConfig
from susurra.framing import FrameLink, FrameType, TransportError, pack_frame, unpack_frame
from susurra import security
from susurra.security import (
    DIRECTION_CLIENT_TO_SERVER,
    DIRECTION_SERVER_TO_CLIENT,
    ROLE_CLIENT,
    ROLE_SERVER,
    AuthenticationError,
    SecureChannel,
    derive_key,
    load_secret,
    open_envelope,
    seal,
)
from tests.fakes import FakeAudioLayer, make_fake_audio_pair
from tests.test_framing import fast_config

KEY = derive_key("correct-horse-battery-staple")
OTHER_KEY = derive_key("a-different-passphrase")


# ---------------------------------------------------------------------------
# Pure helper tests: seal / open_envelope / derive_key, no link involved.
# ---------------------------------------------------------------------------


def test_seal_open_round_trip():
    envelope = seal(
        KEY, msg_id=42, counter=1000, plaintext=b"hello world", direction=DIRECTION_CLIENT_TO_SERVER
    )
    counter, plaintext = open_envelope(
        KEY, msg_id=42, envelope=envelope, direction=DIRECTION_CLIENT_TO_SERVER
    )
    assert counter == 1000
    assert plaintext == b"hello world"


def test_open_envelope_rejects_wrong_direction():
    """The core of the direction-separation fix at the pure-helper level: a
    tag sealed for one direction must not verify for the other -- this is
    what makes a reflected client->server frame fail when replayed back at
    the client (see test_reflection_attack_rejected_and_counter_not_advanced).
    """
    envelope = seal(
        KEY, msg_id=1, counter=1, plaintext=b"hello", direction=DIRECTION_CLIENT_TO_SERVER
    )
    with pytest.raises(AuthenticationError):
        open_envelope(KEY, msg_id=1, envelope=envelope, direction=DIRECTION_SERVER_TO_CLIENT)


@pytest.mark.parametrize(
    "byte_index",
    [
        0,  # counter byte
        2,  # counter byte
        4,  # first payload byte
        7,  # payload byte
        -1,  # last tag byte
        -4,  # tag byte
    ],
)
def test_tampering_any_byte_is_detected(byte_index):
    envelope = bytearray(
        seal(KEY, msg_id=7, counter=5, plaintext=b"payload-bytes", direction=DIRECTION_CLIENT_TO_SERVER)
    )
    envelope[byte_index] ^= 0xFF
    with pytest.raises(AuthenticationError):
        open_envelope(KEY, msg_id=7, envelope=bytes(envelope), direction=DIRECTION_CLIENT_TO_SERVER)


def test_wrong_msg_id_is_rejected():
    envelope = seal(
        KEY, msg_id=1, counter=1, plaintext=b"bound-to-msg-id", direction=DIRECTION_CLIENT_TO_SERVER
    )
    with pytest.raises(AuthenticationError):
        open_envelope(KEY, msg_id=2, envelope=envelope, direction=DIRECTION_CLIENT_TO_SERVER)


def test_wrong_key_is_rejected():
    envelope = seal(
        KEY, msg_id=1, counter=1, plaintext=b"secret stuff", direction=DIRECTION_CLIENT_TO_SERVER
    )
    with pytest.raises(AuthenticationError):
        open_envelope(OTHER_KEY, msg_id=1, envelope=envelope, direction=DIRECTION_CLIENT_TO_SERVER)


@pytest.mark.parametrize(
    "envelope",
    [b"", b"x", b"short", bytes(11)],  # all shorter than COUNTER_SIZE + TAG_SIZE (12)
)
def test_too_short_envelope_rejected_without_crash(envelope):
    with pytest.raises(AuthenticationError):
        open_envelope(KEY, msg_id=1, envelope=envelope, direction=DIRECTION_CLIENT_TO_SERVER)


def test_derive_key_deterministic_and_32_bytes():
    k1 = derive_key("same secret")
    k2 = derive_key("same secret")
    assert k1 == k2
    assert len(k1) == 32


def test_derive_key_differs_for_different_secrets():
    assert derive_key("secret-one") != derive_key("secret-two")


def test_load_secret_prefers_env_var(monkeypatch, tmp_path):
    secret_file = tmp_path / ".susurra-secret"
    secret_file.write_text("from-file\n")
    monkeypatch.setenv("SUSURRA_SECRET", "from-env")
    assert load_secret(path=str(secret_file)) == "from-env"


def test_load_secret_falls_back_to_file(monkeypatch, tmp_path):
    monkeypatch.delenv("SUSURRA_SECRET", raising=False)
    secret_file = tmp_path / ".susurra-secret"
    secret_file.write_text("  from-file-stripped  \n")
    assert load_secret(path=str(secret_file)) == "from-file-stripped"


def test_load_secret_raises_clear_error_when_neither_present(monkeypatch, tmp_path):
    monkeypatch.delenv("SUSURRA_SECRET", raising=False)
    missing_path = tmp_path / "does-not-exist"
    with pytest.raises(RuntimeError, match="SUSURRA_SECRET"):
        load_secret(path=str(missing_path))


# ---------------------------------------------------------------------------
# Adversarial channel tests: real SecureChannels over a fake audio pair.
# ---------------------------------------------------------------------------


def secure_pair(cfg: FramingConfig, key_a: bytes = KEY, key_b: bytes = KEY):
    """A linked (client, server) SecureChannel pair -- `a` is always the
    client role, `b` the server role, so their tags verify each other."""
    a_audio, b_audio = make_fake_audio_pair()
    a = SecureChannel(FrameLink(a_audio, cfg, name="a"), key_a, role=ROLE_CLIENT, name="a")
    b = SecureChannel(FrameLink(b_audio, cfg, name="b"), key_b, role=ROLE_SERVER, name="b")
    return a_audio, b_audio, a, b


def _attacker_link_into(b_audio: FakeAudioLayer, cfg: FramingConfig, seed: int) -> FrameLink:
    """A rogue transmitter that can inject real framed traffic into
    `b_audio`'s receiver, but has no return path for ACKs (the fake pair
    only wires two peers together, and b_audio's peer is already the
    legitimate sender) -- mirrors an attacker's speaker broadcasting into a
    victim's microphone. Callers should tolerate `TransportError` from
    `send_message` on this link, since the ACK can never arrive; the
    injected frame is still delivered to b_audio exactly once before that.
    """
    attacker_audio = FakeAudioLayer(random.Random(seed), name="attacker")
    attacker_audio._link(b_audio)
    link = FrameLink(attacker_audio, cfg, name="attacker")
    link.start(lambda *_: None)
    return link


class _TamperOnceAudioLayer(AudioLayer):
    """Wraps a `FakeAudioLayer`; on the first DATA frame sent, flips one byte
    inside the frame body (the envelope) and repacks the frame with a
    correct CRC, then forwards the mutated frame -- so it still passes
    framing's own corruption check and only the HMAC layer above can catch
    it. Models an attacker who intercepts and edits a real frame in
    flight (and can recompute the CRC), not a shortcut around framing.
    """

    def __init__(self, inner: FakeAudioLayer, byte_offset: int) -> None:
        self._inner = inner
        self._offset = byte_offset
        self._done = False

    def send(self, payload: bytes) -> None:
        if not self._done:
            frame = unpack_frame(payload)
            if frame is not None and frame.type == FrameType.DATA:
                body = bytearray(frame.body)
                idx = self._offset if self._offset < len(body) else len(body) - 1
                body[idx] ^= 0xFF
                payload = pack_frame(FrameType.DATA, frame.msg_id, frame.seq, frame.total, bytes(body))
                self._done = True
        self._inner.send(payload)

    def start_listening(self, on_payload):
        self._inner.start_listening(on_payload)

    def stop(self) -> None:
        self._inner.stop()

    def is_channel_busy(self) -> bool:
        return self._inner.is_channel_busy()


# 7. Legitimate round trip -----------------------------------------------------


def test_legitimate_round_trip_both_directions():
    cfg = fast_config()
    a_audio, b_audio, a, b = secure_pair(cfg)
    a_received, b_received = [], []
    a_got, b_got = threading.Event(), threading.Event()

    def on_a(payload: bytes) -> None:
        a_received.append(payload)
        a_got.set()

    def on_b(payload: bytes) -> None:
        b_received.append(payload)
        b_got.set()
        threading.Thread(target=lambda: b.send_message(b"pong"), daemon=True).start()

    a.start(on_a)
    b.start(on_b)
    try:
        a.send_message(b"ping")
        assert b_got.wait(timeout=2.0)
        assert b_received == [b"ping"]
        assert a_got.wait(timeout=2.0)
        assert a_received == [b"pong"]
        assert a.rejected_count == 0
        assert b.rejected_count == 0
    finally:
        a.stop()
        b.stop()


# 8. Replay attack --------------------------------------------------------------


def test_replay_attack_rejected_by_counter():
    # Small completed_cache_size so that a *second* legitimate delivery
    # evicts the first message's msg_id from framing's own dedup cache --
    # otherwise framing would silently swallow the replay before it ever
    # reached the security layer, and we want to prove SecureChannel's own
    # counter-based replay defense, not framing's incidental dedup.
    cfg = fast_config(completed_cache_size=1)
    a_audio, b_audio, a, b = secure_pair(cfg)
    received = []
    got = threading.Event()

    def on_b(payload: bytes) -> None:
        received.append(payload)
        got.set()

    a.start(lambda p: None)
    b.start(on_b)
    attacker = _attacker_link_into(b_audio, cfg, seed=1)
    try:
        a.send_message(b"first")
        assert got.wait(timeout=2.0)
        assert received == [b"first"]

        # Capture the real DATA frame(s) actually transmitted for "first".
        data_frames = [f for f in (unpack_frame(r) for r in a_audio.sent_log) if f and f.type == FrameType.DATA]
        assert len(data_frames) == 1  # short message fits in one chunk
        captured_msg_id = data_frames[0].msg_id
        captured_envelope = data_frames[0].body

        got.clear()
        received.clear()
        a.send_message(b"second")  # evicts "first" from B's completed_cache
        assert got.wait(timeout=2.0)
        assert received == [b"second"]

        # Replay the captured envelope for "first", same msg_id, via a
        # rogue transmitter -- real framing chunking/CRC/reassembly, not a
        # shortcut.
        got.clear()
        received.clear()
        try:
            attacker.send_message(captured_envelope, msg_id=captured_msg_id)
        except TransportError:
            pass  # no return path for the ACK; the injection still happened
        time.sleep(0.3)
        assert received == []
        assert b.rejected_count >= 1
    finally:
        a.stop()
        b.stop()
        attacker.stop()


# 8b. Reflection attack: a captured client->server frame replayed at the
#     client itself must fail (direction separation), and must not poison
#     the client's own replay-protection counter -------------------------------


def test_reflection_attack_rejected_and_counter_not_advanced():
    """An acoustic attacker can record a legitimate client->server frame and
    play it back into the client's own microphone. Before direction
    separation, the tag still verified (same key/msg_id/counter/plaintext),
    the reflected frame's counter -- an independent value from what the
    client's rx side is tracking -- could exceed the client's
    `last_seen_rx` and get accepted, permanently advancing it past every
    future genuine server reply (a session-killing DoS). With direction
    separation, the client only accepts frames tagged with the server's
    direction, so the reflected (client-direction-tagged) frame fails tag
    verification and is dropped before the counter is ever touched.
    """
    cfg = fast_config()
    a_audio, b_audio, a, b = secure_pair(cfg)  # a = client, b = server
    a_received = []
    a.start(lambda p: a_received.append(p))
    b.start(lambda p: None)
    attacker = _attacker_link_into(a_audio, cfg, seed=3)
    try:
        a.send_message(b"client-to-server-secret")  # blocks until b's ACK

        data_frames = [
            f for f in (unpack_frame(r) for r in a_audio.sent_log) if f and f.type == FrameType.DATA
        ]
        assert len(data_frames) == 1  # short message fits in one chunk
        captured_msg_id = data_frames[0].msg_id
        captured_envelope = data_frames[0].body

        last_seen_rx_before = a.last_seen_rx
        rejected_before = a.rejected_count

        # Reflect the captured frame back at `a` (the client) via a rogue
        # transmitter injecting straight into a_audio's receiver.
        try:
            attacker.send_message(captured_envelope, msg_id=captured_msg_id)
        except TransportError:
            pass  # no return path for the ACK; the injection still happened
        time.sleep(0.3)

        assert a_received == []
        assert a.rejected_count > rejected_before
        assert a.last_seen_rx == last_seen_rx_before
    finally:
        a.stop()
        b.stop()
        attacker.stop()


# 9. Forgery: well-framed but unsigned/garbage payload -------------------------


def test_forgery_unsigned_garbage_rejected():
    cfg = fast_config()
    a_audio, b_audio, a, b = secure_pair(cfg)
    received = []
    b.start(lambda p: received.append(p))
    a.start(lambda p: None)
    attacker = _attacker_link_into(b_audio, cfg, seed=2)
    try:
        try:
            attacker.send_message(b"totally-unsigned-garbage-that-is-not-an-envelope")
        except TransportError:
            pass
        time.sleep(0.3)
        assert received == []
        assert b.rejected_count >= 1
    finally:
        a.stop()
        b.stop()
        attacker.stop()


# 10. Tampered: valid envelope with one flipped payload byte -------------------


def test_tampered_payload_byte_rejected():
    cfg = fast_config()
    a_audio, b_audio = make_fake_audio_pair()
    a_tampering = _TamperOnceAudioLayer(a_audio, byte_offset=security.COUNTER_SIZE)  # first plaintext byte
    a = SecureChannel(FrameLink(a_tampering, cfg, name="a"), KEY, role=ROLE_CLIENT, name="a")
    b = SecureChannel(FrameLink(b_audio, cfg, name="b"), KEY, role=ROLE_SERVER, name="b")
    received = []
    a.start(lambda p: None)
    b.start(lambda p: received.append(p))
    try:
        a.send_message(b"hello-tamper-me")
        time.sleep(0.3)
        assert received == []
        assert b.rejected_count >= 1
    finally:
        a.stop()
        b.stop()


# 11. Wrong-key peer: everything it sends is dropped ---------------------------


def test_wrong_key_peer_all_dropped():
    cfg = fast_config()
    a_audio, b_audio, a, b = secure_pair(cfg, key_a=derive_key("attacker-secret"), key_b=KEY)
    received = []
    a.start(lambda p: None)
    b.start(lambda p: received.append(p))
    try:
        a.send_message(b"hello")
        time.sleep(0.3)
        assert received == []
        assert b.rejected_count >= 1
    finally:
        a.stop()
        b.stop()


# 12. Stale counter: equal to the last accepted one -----------------------------


def test_stale_counter_equal_to_last_accepted_rejected():
    cfg = fast_config()
    a_audio, b_audio = make_fake_audio_pair()
    a_link = FrameLink(a_audio, cfg, name="a")
    b = SecureChannel(FrameLink(b_audio, cfg, name="b"), KEY, role=ROLE_SERVER, name="b")
    received = []
    got = threading.Event()
    b.start(lambda p: (received.append(p), got.set()))
    a_link.start(lambda *_: None)
    try:
        stale_counter = int(time.time())
        env1 = seal(
            KEY, msg_id=1, counter=stale_counter, plaintext=b"one",
            direction=DIRECTION_CLIENT_TO_SERVER,
        )
        a_link.send_message(env1, msg_id=1)
        assert got.wait(timeout=2.0)
        assert received == [b"one"]

        got.clear()
        received.clear()
        env2 = seal(
            KEY, msg_id=2, counter=stale_counter, plaintext=b"two",
            direction=DIRECTION_CLIENT_TO_SERVER,
        )  # same counter value
        a_link.send_message(env2, msg_id=2)
        time.sleep(0.3)
        assert received == []
        assert b.rejected_count >= 1
    finally:
        a_link.stop()
        b.stop()


# 13. Counters survive a simulated restart --------------------------------------


def test_counter_survives_simulated_restart(monkeypatch):
    cfg = fast_config()
    a_audio, b_audio = make_fake_audio_pair()
    b = SecureChannel(FrameLink(b_audio, cfg, name="b"), KEY, role=ROLE_SERVER, name="b")
    received = []
    got = threading.Event()
    b.start(lambda p: (received.append(p), got.set()))

    fake_now = [1_700_000_000.0]
    monkeypatch.setattr(security.time, "time", lambda: fake_now[0])

    a1 = SecureChannel(FrameLink(a_audio, cfg, name="a1"), KEY, role=ROLE_CLIENT, name="a1")
    a2 = None
    try:
        a1.start(lambda p: None)
        a1.send_message(b"before-restart")
        assert got.wait(timeout=2.0)
        assert received == [b"before-restart"]
        # Deliberately do NOT call a1.stop(): a real restart doesn't tear
        # down the acoustic hardware, just the process talking to it. We
        # advance the mocked clock (never sleep) to deterministically
        # guarantee the new process's time-seeded counter exceeds the old
        # high-water mark.
        fake_now[0] += 10.0

        got.clear()
        received.clear()
        a2 = SecureChannel(FrameLink(a_audio, cfg, name="a2"), KEY, role=ROLE_CLIENT, name="a2")
        a2.start(lambda p: None)
        a2.send_message(b"after-restart")
        assert got.wait(timeout=2.0)
        assert received == [b"after-restart"]
        assert b.rejected_count == 0
    finally:
        if a2 is not None:
            a2.stop()
        b.stop()
