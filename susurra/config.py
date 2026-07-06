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
