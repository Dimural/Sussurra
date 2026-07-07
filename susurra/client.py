"""Cold-side stack assembly and the `susurra-call` scripted MCP client.

`connect()` is the cold-side mirror of `susurra.server.run_server`: it wires
the same `FrameLink` -> `SecureChannel` -> `susurra_transport` stack, but
instead of running a server on top, it opens a stock `mcp.ClientSession` and
hands back the initialized session. This productizes the wiring pattern used
in tests/test_transport.py and tests/test_server.py.

`main()` is `susurra-call`: a plain (no AI) scripted client that proves
initialize -> tools/list -> tools/call over sound, the plan's Phase 4
milestone before the agent loop (`susurra.agent`) is layered on top. It also
doubles as the plan's Phase 5 measurement instrument: `--repeat N` times a
tool call and reports the median round-trip time, and the initialize
handshake itself is timed and printed, since "even protocol initialization
happens over sound" is part of the point.
"""

from __future__ import annotations

import argparse
import functools
import statistics
import sys
import time
from contextlib import asynccontextmanager

import anyio
from mcp import ClientSession
from mcp.types import CallToolResult

from susurra.audio import AudioLayer
from susurra.config import FramingConfig
from susurra.console import add_audio_args, build_audio, configure_logging, load_secret_or_exit
from susurra.framing import FrameLink
from susurra.security import ROLE_CLIENT, SecureChannel, derive_key
from susurra.transport import susurra_transport

DEFAULT_CLIENT_NAME = "susurra-client"


@asynccontextmanager
async def connect(
    audio: AudioLayer,
    key: bytes,
    *,
    framing_config: FramingConfig | None = None,
    client_name: str = DEFAULT_CLIENT_NAME,
):
    """Assemble the cold-side stack over `audio` and yield a ready session.

    Builds `FrameLink` -> `SecureChannel(role="client", name=client_name)` ->
    `susurra_transport`, opens a stock `mcp.ClientSession` on top, and
    performs `await session.initialize()` before yielding -- callers get a
    session that is immediately ready for `list_tools()`/`call_tool()`.
    Tears both the session and the transport down cleanly on exit.
    """
    framing_config = framing_config or FramingConfig()
    link = FrameLink(audio, framing_config, name=client_name)
    channel = SecureChannel(link, key, role=ROLE_CLIENT, name=client_name)

    async with susurra_transport(channel) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            yield session


# ---------------------------------------------------------------------------
# susurra-call: argument parsing.
# ---------------------------------------------------------------------------


def _coerce(raw: str) -> object:
    """Coerce a raw `--arg` value: try int, then float, else leave as str."""
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


def parse_tool_arg(value: str) -> tuple[str, object]:
    """Parse one `--arg key=value` into `(key, coerced_value)`."""
    key, sep, raw = value.partition("=")
    if not sep:
        raise argparse.ArgumentTypeError(f"--arg must be key=value, got {value!r}")
    return key, _coerce(raw)


def median_rtt(samples: list[float]) -> float:
    """Median of a list of round-trip-time samples, in seconds."""
    return statistics.median(samples)


def build_arg_parser() -> argparse.ArgumentParser:
    """The `susurra-call` argument parser (factored out for testing)."""
    parser = argparse.ArgumentParser(
        prog="susurra-call",
        description="Scripted MCP client: call a susurra-server tool over sound.",
    )
    parser.add_argument(
        "tool",
        nargs="?",
        default=None,
        help="tool name to call; omit to list the tools the server offers",
    )
    parser.add_argument(
        "--arg",
        action="append",
        default=[],
        dest="tool_args",
        metavar="KEY=VALUE",
        type=parse_tool_arg,
        help="a tool argument as key=value (repeatable); value is coerced to "
        "int, then float, else left as a string",
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="call the tool this many times (default: 1); prints each "
        "round-trip time and the median",
    )
    add_audio_args(parser)
    return parser


def _result_text(result: CallToolResult) -> str:
    """Join the text content blocks of a `CallToolResult` into one string."""
    parts = [block.text for block in result.content if getattr(block, "type", None) == "text"]
    return "\n".join(parts) if parts else str(result.content)


async def _run(audio: AudioLayer, key: bytes, tool: str | None, tool_args: dict, repeat: int) -> None:
    t0 = time.monotonic()
    async with connect(audio, key) as session:
        handshake_s = time.monotonic() - t0
        print(f"initialize handshake: {handshake_s:.2f}s (even this happens over sound)")

        if tool is None:
            tools = await session.list_tools()
            for t in tools.tools:
                print(f"  {t.name}: {t.description}")
            return

        rtts: list[float] = []
        for i in range(repeat):
            call_t0 = time.monotonic()
            result = await session.call_tool(tool, tool_args)
            rtt = time.monotonic() - call_t0
            rtts.append(rtt)
            print(f"[{i + 1}/{repeat}] {_result_text(result)}  ({rtt:.2f}s)")

        if len(rtts) > 1:
            print(f"median RTT over {len(rtts)} calls: {median_rtt(rtts):.2f}s")


def main() -> None:
    """Console entry point: `susurra-call`."""
    args = build_arg_parser().parse_args()
    configure_logging(args.verbose)

    secret = load_secret_or_exit("susurra-call")
    key = derive_key(secret)
    audio = build_audio(args)
    tool_args = dict(args.tool_args)

    try:
        anyio.run(functools.partial(_run, audio, key, args.tool, tool_args, args.repeat))
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)


if __name__ == "__main__":
    main()
