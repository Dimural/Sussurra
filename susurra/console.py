"""Shared CLI plumbing for susurra's three console entry points.

`susurra-server`, `susurra-call`, and `susurra-agent` all need exactly the
same three things: a timestamped logger configuration (so the per-layer log
lines from `susurra.framing`/`susurra.security`/`susurra.transport` double as
a live status display), a "load the shared secret or exit with a clear
message" step, and the `--protocol`/`--volume`/`-v` flags wired to a
`GgwaveAudio` instance. Factoring them here means the three scripts can't
drift from each other -- this module has no behavior of its own beyond what
`susurra.server`'s `main()` had before this module existed.
"""

from __future__ import annotations

import argparse
import logging
import sys

from susurra.audio import GgwaveAudio
from susurra.config import AudioConfig
from susurra.security import load_secret

logger = logging.getLogger("susurra.console")


def configure_logging(verbose: bool) -> None:
    """Set up the shared timestamped, level + logger-name log format."""
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def load_secret_or_exit(prog: str) -> str:
    """Load the shared secret, or print a `{prog}: ...` message and exit(1).

    Wraps `susurra.security.load_secret`'s `RuntimeError` so every console
    script reports the same clear, actionable message instead of a
    traceback.
    """
    try:
        return load_secret()
    except RuntimeError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


def add_audio_args(parser: argparse.ArgumentParser) -> None:
    """Add the shared `--protocol`/`--volume`/`-v` flags to `parser`."""
    defaults = AudioConfig()
    parser.add_argument(
        "--protocol",
        type=int,
        default=defaults.protocol_id,
        help=f"ggwave protocol id (default: {defaults.protocol_id})",
    )
    parser.add_argument(
        "--volume",
        type=int,
        default=defaults.volume,
        help=f"ggwave transmit volume (default: {defaults.volume})",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="enable DEBUG logging",
    )


def build_audio(args: argparse.Namespace) -> GgwaveAudio:
    """Build a `GgwaveAudio` from parsed `--protocol`/`--volume` args."""
    return GgwaveAudio(AudioConfig(protocol_id=args.protocol, volume=args.volume))
