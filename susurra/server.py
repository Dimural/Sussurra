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

import anyio

from susurra.audio import AudioLayer
from susurra.config import FramingConfig
from susurra.console import add_audio_args, build_audio, configure_logging, load_secret_or_exit
from susurra.demo_tools import build_demo_server
from susurra.framing import FrameLink
from susurra.security import ROLE_SERVER, SecureChannel, derive_key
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
    channel = SecureChannel(link, key, role=ROLE_SERVER, name="server")
    mcp_server = build_demo_server(require_approval=require_approval)

    async with susurra_transport(channel) as (read_stream, write_stream):
        await mcp_server._mcp_server.run(
            read_stream,
            write_stream,
            mcp_server._mcp_server.create_initialization_options(),
        )


def build_arg_parser() -> argparse.ArgumentParser:
    """The `susurra-server` argument parser (factored out for testing)."""
    parser = argparse.ArgumentParser(
        prog="susurra-server",
        description="Serve the Susurra demo MCP tools (btc_price, weather) over sound.",
    )
    parser.add_argument(
        "--approve",
        action="store_true",
        help="require an operator keypress to approve each tool call before it runs",
    )
    add_audio_args(parser)
    return parser


def main() -> None:
    """Console entry point: `susurra-server`."""
    args = build_arg_parser().parse_args()
    configure_logging(args.verbose)

    secret = load_secret_or_exit("susurra-server")
    key = derive_key(secret)
    audio = build_audio(args)

    print("susurra-demo server: tools = btc_price, weather")
    print(f"approval mode: {'ON' if args.approve else 'off'}")
    print("listening on the air (Ctrl-C to stop)")

    try:
        anyio.run(functools.partial(run_server, audio, key, require_approval=args.approve))
    except KeyboardInterrupt:
        print("\nshutting down")


if __name__ == "__main__":
    main()
