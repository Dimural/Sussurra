"""Security layer: HMAC authentication and replay protection on top of framing.

Sound is a broadcast medium: anyone in acoustic range can record traffic and
replay it, or synthesize their own tones and inject them straight into a
microphone. This module wraps every plaintext message in a signed envelope
before handing it to `FrameLink`, and verifies every inbound envelope before
any byte of it reaches application code. It fails closed: any verification
failure is a silent drop (logged, counted), never an exception raised into
the message callback and never partial/unverified data delivered.

Signed envelope format (12 bytes of overhead)::

    envelope = counter(4B, uint32 BE) || plaintext || tag(8B)
    tag = HMAC-SHA256(key, msg_id(2B, uint16 BE) || counter(4B) || plaintext)[:8]

`msg_id` is chosen by this layer and passed down to `FrameLink.send_message`,
binding the tag to the specific framing msg_id so an attacker can't graft a
captured envelope onto different framing metadata. On receive, the tag is
recomputed using the msg_id `FrameLink` reports for the reassembled message.

Only `hmac` and `hashlib` from the standard library are used, and all tag
comparisons go through `hmac.compare_digest` (constant-time). Nothing here
is homemade cryptography.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import random
import struct
import time
from pathlib import Path
from typing import Callable, Optional

from susurra.framing import FrameLink

logger = logging.getLogger("susurra.security")

COUNTER_SIZE = 4  # uint32 BE
TAG_SIZE = 8  # truncated HMAC-SHA256
MSG_ID_SIZE = 2  # uint16 BE, matches framing's msg_id width

_COUNTER_STRUCT = struct.Struct(">I")
_MSG_ID_STRUCT = struct.Struct(">H")

MAX_MSG_ID = 0xFFFF


class AuthenticationError(Exception):
    """Raised by `open_envelope` when an envelope fails verification.

    Internal use only: `SecureChannel` catches this at the receive boundary,
    logs and counts it, and drops the message. It must never propagate to
    an application's `on_message` callback.
    """


def derive_key(secret: str) -> bytes:
    """Derive a 32-byte HMAC key from a human-typed passphrase.

    Both endpoints type the same secret out-of-band (never transmitted over
    the sound channel); this just gives a fixed-length, uniformly-random-
    looking key from whatever string a human chooses.
    """
    return hashlib.sha256(secret.encode("utf-8")).digest()


def load_secret(env_var: str = "SUSURRA_SECRET", path: str = ".susurra-secret") -> str:
    """Load the shared secret from an environment variable, else a file.

    Checks `env_var` first, then reads `path` (stripped of surrounding
    whitespace/newline). Raises a clear error naming both options if
    neither is available -- there is no silent fallback to an empty or
    default secret.
    """
    value = os.environ.get(env_var)
    if value:
        return value

    candidate = Path(path)
    if candidate.exists():
        text = candidate.read_text().strip()
        if text:
            return text

    raise RuntimeError(
        f"No shared secret found: set the {env_var} environment variable "
        f"or create a {path!r} file containing the passphrase."
    )


def _compute_tag(key: bytes, msg_id: int, counter_bytes: bytes, plaintext: bytes) -> bytes:
    msg_id_bytes = _MSG_ID_STRUCT.pack(msg_id)
    digest = hmac.new(key, msg_id_bytes + counter_bytes + plaintext, hashlib.sha256).digest()
    return digest[:TAG_SIZE]


def seal(key: bytes, msg_id: int, counter: int, plaintext: bytes) -> bytes:
    """Build a signed envelope: counter || plaintext || tag."""
    counter_bytes = _COUNTER_STRUCT.pack(counter)
    tag = _compute_tag(key, msg_id, counter_bytes, plaintext)
    return counter_bytes + plaintext + tag


def open_envelope(key: bytes, msg_id: int, envelope: bytes) -> tuple[int, bytes]:
    """Verify and unwrap an envelope, returning (counter, plaintext).

    Raises `AuthenticationError` for any envelope that isn't authentic:
    too short to even contain a counter+tag, or a tag that doesn't match
    (wrong key, wrong msg_id, tampered counter/plaintext/tag). Never raises
    IndexError/struct.error -- every malformed input is turned into
    AuthenticationError.
    """
    if len(envelope) < COUNTER_SIZE + TAG_SIZE:
        raise AuthenticationError(
            f"envelope too short: {len(envelope)} bytes, need at least "
            f"{COUNTER_SIZE + TAG_SIZE}"
        )

    counter_bytes = envelope[:COUNTER_SIZE]
    tag = envelope[-TAG_SIZE:]
    plaintext = envelope[COUNTER_SIZE:-TAG_SIZE]

    expected_tag = _compute_tag(key, msg_id, counter_bytes, plaintext)
    if not hmac.compare_digest(tag, expected_tag):
        raise AuthenticationError("bad tag")

    (counter,) = _COUNTER_STRUCT.unpack(counter_bytes)
    return counter, plaintext


class SecureChannel:
    """Authenticates and replay-protects messages sent over a `FrameLink`.

    Counter scheme (restart-safe): the tx counter initializes to
    `int(time.time())` and increments by 1 per message sent, rather than
    starting from 0/1. A pure 1, 2, 3, ... counter would reset to a low
    value every time the process restarts, and the peer -- which remembers
    the high-water mark it last accepted -- would then reject every
    message from the restarted sender until the counter climbed back past
    the old mark. Seeding from coarse wall-clock time keeps counters
    monotonically increasing across restarts without persisting any state
    to disk, which is exactly what the project plan allows ("a
    monotonically increasing counter (or coarse timestamp)"). Two restarts
    within the same wall-clock second could in principle collide, but the
    very first message after a restart would then just need to be resent
    (rejected as non-increasing, not falsely accepted) -- fail closed still
    holds.

    `last_seen_rx` starts at 0, so the first message received from a given
    key is always accepted; every message after that must carry a counter
    strictly greater than the last one accepted.
    """

    def __init__(self, link: FrameLink, key: bytes, name: str = "") -> None:
        self.link = link
        self.key = key
        self.name = name

        self._tx_counter = int(time.time())
        self.last_seen_rx = 0
        self.rejected_count = 0

        self._on_message: Optional[Callable[[bytes], None]] = None

    def start(self, on_message: Callable[[bytes], None]) -> None:
        self._on_message = on_message
        self.link.start(self._on_frame_message)

    def stop(self) -> None:
        self.link.stop()

    def send_message(self, plaintext: bytes) -> None:
        self._tx_counter += 1
        msg_id = random.randrange(0, MAX_MSG_ID + 1)
        envelope = seal(self.key, msg_id, self._tx_counter, plaintext)
        self.link.send_message(envelope, msg_id)

    # -- receive path: fail closed, no partially-verified data ever reaches
    #    the application callback ------------------------------------------

    def _on_frame_message(self, envelope: bytes, msg_id: int) -> None:
        try:
            counter, plaintext = open_envelope(self.key, msg_id, envelope)
        except AuthenticationError as exc:
            self.rejected_count += 1
            logger.warning(
                "[%s] rejected envelope msg_id=%d: %s", self.name, msg_id, exc
            )
            return

        if counter <= self.last_seen_rx:
            self.rejected_count += 1
            logger.warning(
                "[%s] replay rejected: msg_id=%d counter=%d <= last_seen_rx=%d",
                self.name,
                msg_id,
                counter,
                self.last_seen_rx,
            )
            return

        self.last_seen_rx = counter
        on_message = self._on_message
        if on_message is not None:
            on_message(plaintext)
