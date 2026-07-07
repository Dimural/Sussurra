"""Configuration for the Susurra audio layer."""

from dataclasses import dataclass


@dataclass
class AudioConfig:
    """Tunable parameters for the ggwave-based audio transport.

    Note: ggwave's encoder/decoder are fixed to operate on 48 kHz mono
    float32 samples. `sample_rate` is exposed for documentation/plumbing
    purposes only -- changing it away from 48000 is unsupported and will
    break encode/decode round-tripping.
    """

    protocol_id: int = 0
    volume: int = 20
    sample_rate: int = 48000
    block_size: int = 1024
    busy_rms_threshold: float = 0.01
    busy_window_s: float = 0.25


@dataclass
class FramingConfig:
    """Tunable parameters for the framing/reliability layer (`susurra.framing`).

    Timeouts default to values suited to the real acoustic channel (slow,
    ~60 ms/byte + ~0.8s overhead per transmission); tests should construct
    their own `FramingConfig` with much smaller timeouts to stay fast.
    """

    chunk_payload_size: int = 100
    max_chunks: int = 20
    ack_timeout_s: float = 30.0
    # ~60 ms/byte + ~0.8s per-transmission overhead means one DATA frame at
    # the default chunk_payload_size=100 takes ~0.8 + 100*0.06 = 6.8s, call
    # it ~7.2s with framing overhead -- so the gap between two *received*
    # chunks after a single mid-round drop can be ~2x that (~14.4s). This
    # must comfortably exceed 2x worst-case per-chunk airtime, or the
    # receiver fires a NACK while the sender is still transmitting the
    # round (a wasteful, stale NACK that burns the retry budget).
    chunk_gap_timeout_s: float = 25.0
    retry_rounds: int = 3
    backoff_min_s: float = 0.2
    backoff_max_s: float = 1.0
    completed_cache_size: int = 8
    # The CRC that guards DATA frames is unkeyed, so anyone in acoustic range
    # can mint valid-looking DATA frames with arbitrary distinct msg_ids;
    # each new msg_id otherwise creates a live _PartialMessage entry and a
    # daemon threading.Timer with no ceiling. This caps how many partial
    # (incomplete) messages FrameLink tracks at once; past the cap, the
    # oldest partial is evicted (its gap timer cancelled) to make room, so
    # attacker noise can't starve a slow legitimate message.
    max_partial_messages: int = 16
