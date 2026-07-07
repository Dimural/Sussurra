"""MCP transport bridge: an async-compatible adapter over `SecureChannel`.

`susurra.security.SecureChannel` is thread/callback based -- `start()`
registers an `on_message` callback that fires on a background thread,
`send_message` blocks the calling thread for potentially minutes of
acoustic airtime, and `stop()` tears it down. The `mcp` SDK, on the other
hand, represents a transport as an async context manager yielding a pair of
`anyio` memory-object streams (see `mcp.server.stdio.stdio_server` for the
reference shape): a `read_stream` the session consumes `SessionMessage |
Exception` from, and a `write_stream` the session pushes `SessionMessage`s
onto.

`susurra_transport` is the bridge between the two worlds, so a stock
`mcp.ClientSession` and a stock lowlevel `Server`/`FastMCP` can talk to each
other through the full susurra stack (security -> framing -> audio) with
neither knowing sound is underneath. It owns the `SecureChannel`'s lifecycle
while the context manager is open (`start()` on entry, `stop()` on exit) --
lifecycle only, not construction: the caller builds the stack (audio,
FrameLink, SecureChannel) and must not have started the channel yet.

Thread <-> async handoff
-------------------------
Inbound: `on_message` (SecureChannel's background delivery thread) does the
minimal thing a callback running on someone else's thread should ever do --
push the plaintext onto a plain `queue.Queue` and return immediately. A pump
*task* on the event loop drains that queue via
`anyio.to_thread.run_sync(inbound_q.get)` (a blocking call, but parked on a
worker thread so it never blocks the loop), decompresses and parses each
item, and forwards it to `read_stream`.

Outbound: a second pump task drains `write_stream` (a purely async
operation -- no thread needed for that half) and, for each message,
serializes + compresses it, then hands the actual send to a worker thread
via `anyio.to_thread.run_sync(channel.send_message, ...)`, since
`send_message` can block for minutes of retransmission rounds and must
never block the event loop.

A message that fails to decompress or parse is **dropped and logged**, not
forwarded as an `Exception` object on the read stream. This deliberately
diverges from `stdio_server` (which does forward parse exceptions): stdio is
a point-to-point, reliable pipe where a malformed line means something is
seriously wrong with the peer process. Sound is a broadcast medium -- an
attacker's noise, another device's chirps, or a corrupted-but-CRC-passing
frame can all reach this layer, and none of that should ever be capable of
poisoning a live MCP session. (A `TransportError` from the *outbound* side is
different: it means our own send genuinely failed after every retry, so it
is forwarded as an exception -- the session is entitled to know that.)

Shutdown: on context exit, a sentinel object is pushed onto the inbound
queue so the blocked `inbound_q.get()` worker thread wakes up and the pump
task can exit without waiting on a message that will never come; the pump
task group's cancel scope is also cancelled, as a safety net for the
outbound pump in case its peer stream wasn't already closed by the session
that owns it. `channel.stop()` runs last, once both pumps have wound down.
"""

from __future__ import annotations

import logging
import queue
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp import types
from mcp.shared.message import SessionMessage

from susurra import wire
from susurra.framing import TransportError

if TYPE_CHECKING:
    from susurra.security import SecureChannel

logger = logging.getLogger("susurra.transport")

# Sentinel pushed onto the inbound queue to wake and stop the inbound pump's
# worker thread on shutdown. Distinct from any real payload (always non-empty
# bytes).
_STOP = object()


@asynccontextmanager
async def susurra_transport(channel: "SecureChannel"):
    """Bridge a not-yet-started `SecureChannel` to the mcp SDK's stream pair.

    Usage mirrors any other mcp transport::

        async with susurra_transport(channel) as (read_stream, write_stream):
            await mcp.ClientSession(read_stream, write_stream).initialize()
            # or: await server.run(read_stream, write_stream, init_options)

    Starts `channel` on entry and stops it on exit. `channel` must not
    already be started.
    """
    read_stream_writer: MemoryObjectSendStream
    read_stream: MemoryObjectReceiveStream
    write_stream: MemoryObjectSendStream
    write_stream_reader: MemoryObjectReceiveStream

    read_stream_writer, read_stream = anyio.create_memory_object_stream(0)
    write_stream, write_stream_reader = anyio.create_memory_object_stream(0)

    inbound_q: "queue.Queue[object]" = queue.Queue()

    def _on_message(plaintext: bytes) -> None:
        # Runs on SecureChannel's background delivery thread: do the
        # minimal thing and get out.
        inbound_q.put(plaintext)

    async def _inbound_pump() -> None:
        async with read_stream_writer:
            while True:
                item = await anyio.to_thread.run_sync(inbound_q.get)
                if item is _STOP:
                    return

                compressed: bytes = item  # type: ignore[assignment]
                try:
                    decompressed = wire.decompress(compressed)
                    message = types.JSONRPCMessage.model_validate_json(decompressed)
                except Exception as exc:
                    logger.warning(
                        "dropping unparseable inbound message (%d bytes): %s",
                        len(compressed),
                        exc,
                    )
                    continue

                logger.info(
                    "inbound message: %d compressed bytes -> %d decompressed bytes",
                    len(compressed),
                    len(decompressed),
                )
                try:
                    await read_stream_writer.send(SessionMessage(message))
                except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                    # The session's own read stream is already closed (it
                    # tore down its side first); nothing left to deliver to.
                    return

    async def _outbound_pump() -> None:
        async with write_stream_reader:
            async for session_message in write_stream_reader:
                data = session_message.message.model_dump_json(
                    by_alias=True, exclude_none=True
                ).encode("utf-8")
                compressed = wire.compress(data)
                logger.info(
                    "outbound message: %d bytes -> %d compressed bytes",
                    len(data),
                    len(compressed),
                )
                try:
                    await anyio.to_thread.run_sync(channel.send_message, compressed)
                except TransportError as exc:
                    logger.warning("outbound send failed after retries: %s", exc)
                    try:
                        await read_stream_writer.send(exc)
                    except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                        pass

    try:
        # channel.start() happens inside this try (not before it) so that a
        # failure partway through starting the audio backend still runs the
        # `finally: channel.stop()` below -- otherwise a raised start()
        # would leak whatever the audio thread/stream it managed to bring
        # up before failing.
        channel.start(_on_message)
        async with anyio.create_task_group() as tg:
            tg.start_soon(_inbound_pump)
            tg.start_soon(_outbound_pump)
            try:
                yield read_stream, write_stream
            finally:
                # Wake the inbound pump's blocked worker thread, then cancel
                # both pumps as a safety net (in particular for the
                # outbound pump, if its peer stream wasn't already closed).
                inbound_q.put(_STOP)
                tg.cancel_scope.cancel()
    finally:
        channel.stop()
