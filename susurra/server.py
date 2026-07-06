"""Hot-side stack assembly and the `susurra-server` console entry point.

Wires the real audio backend through `FrameLink` -> `SecureChannel` ->
`susurra_transport` and runs the demo tool server (`susurra.demo_tools`) on
top, so a stock `mcp` lowlevel server serves real tool calls over sound. The
console script (`main`) is the operator-facing half: it loads the shared
secret, configures logging so the per-layer log lines (susurra.framing,
susurra.security, susurra.transport, susurra.tools) double as a live status
display, and runs until Ctrl-C.
"""

from __future__ import annotations

import argparse
import functools
import logging
import sys

import anyio

from susurra.audio import AudioLayer, GgwaveAudio
from susurra.config import AudioConfig, FramingConfig
from susurra.demo_tools import build_demo_server
from susurra.framing import FrameLink
from susurra.security import SecureChannel, derive_key, load_secret
from susurra.transport import susurra_transport

logger = logging.getLogger("susurra.server")


async def run_server(
    audio: AudioLayer,
    key: bytes,
    *,
    require_approval: bool = False,
    framing_config: FramingConfig | None = None,
) -> None:
    """Assemble the stack over `audio` and serve the demo tools until cancelled."""
    framing_config = framing_config or FramingConfig()
    link = FrameLink(audio, framing_config, name="server")
    channel = SecureChannel(link, key, name="server")
    mcp_server = build_demo_server(require_approval=require_approval)

    async with susurra_transport(channel) as (read_stream, write_stream):
        await mcp_server._mcp_server.run(
            read_stream,
            write_stream,
            mcp_server._mcp_server.create_initialization_options(),
        )


def build_arg_parser() -> argparse.ArgumentParser:
    """The `susurra-server` argument parser (factored out for testing)."""
    defaults = AudioConfig()
    parser = argparse.ArgumentParser(
        prog="susurra-server",
        description="Serve the Susurra demo MCP tools (btc_price, weather) over sound.",
    )
    parser.add_argument(
        "--approve",
        action="store_true",
        help="require an operator keypress to approve each tool call before it runs",
    )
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
    return parser


def _configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def main() -> None:
    """Console entry point: `susurra-server`."""
    args = build_arg_parser().parse_args()
    _configure_logging(args.verbose)

    try:
        secret = load_secret()
    except RuntimeError as exc:
        print(f"susurra-server: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc

    key = derive_key(secret)
    audio = GgwaveAudio(AudioConfig(protocol_id=args.protocol, volume=args.volume))

    print("susurra-demo server: tools = btc_price, weather")
    print(f"approval mode: {'ON' if args.approve else 'off'}")
    print("listening on the air (Ctrl-C to stop)")

    try:
        anyio.run(functools.partial(run_server, audio, key, require_approval=args.approve))
    except KeyboardInterrupt:
        print("\nshutting down")


if __name__ == "__main__":
    main()
