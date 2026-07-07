"""Tests for `susurra.transport`: the async bridge between `SecureChannel`
(threaded, blocking) and the `mcp` SDK's anyio-stream transport interface.

Every test here builds the *full* stack -- fake audio (tests/fakes.py) ->
FrameLink -> SecureChannel -> susurra_transport -- and drives real `mcp` SDK
objects (`ClientSession`, a lowlevel `Server` behind `FastMCP`) over it. This
is the project's "transparency proof": stock MCP code must run over sound
without knowing sound is underneath.

No async pytest plugin is installed in this project's venv, so async test
bodies are plain `async def` functions driven via `anyio.run(...)` from
ordinary (sync) `test_*` functions.
"""

from __future__ import annotations

import functools
import logging
import random
import threading
import time

import anyio

import mcp.types as types
from mcp import ClientSession
from mcp.server.fastmcp import FastMCP
from mcp.shared.message import SessionMessage

from susurra.config import FramingConfig
from susurra.framing import FrameLink, TransportError
from susurra.security import ROLE_CLIENT, ROLE_SERVER, SecureChannel, derive_key
from susurra.transport import susurra_transport
from tests.fakes import FakeAudioLayer, make_fake_audio_pair

KEY = derive_key("mcp-over-sound-test-secret")


def fast_config(**overrides) -> FramingConfig:
    """A FramingConfig with short timeouts, suited to in-memory fakes."""
    fields = dict(
        chunk_payload_size=100,
        max_chunks=40,
        ack_timeout_s=0.3,
        chunk_gap_timeout_s=0.15,
        retry_rounds=3,
        backoff_min_s=0.0,
        backoff_max_s=0.01,
        completed_cache_size=8,
    )
    fields.update(overrides)
    return FramingConfig(**fields)


def build_channel_pair(cfg: FramingConfig | None = None):
    """A linked (client, server) SecureChannel pair over fake audio.

    `a_audio` backs `client_channel`, `b_audio` backs `server_channel`;
    `a_audio.send(...)` delivers into `b_audio`'s receiver and vice versa
    (see tests/fakes.py:make_fake_audio_pair).
    """
    cfg = cfg or fast_config()
    a_audio, b_audio = make_fake_audio_pair()
    client_channel = SecureChannel(
        FrameLink(a_audio, cfg, name="client"), KEY, role=ROLE_CLIENT, name="client"
    )
    server_channel = SecureChannel(
        FrameLink(b_audio, cfg, name="server"), KEY, role=ROLE_SERVER, name="server"
    )
    return a_audio, b_audio, client_channel, server_channel


def make_test_server() -> FastMCP:
    server = FastMCP("susurra-test-server")

    @server.tool()
    def add(a: int, b: int) -> str:
        """Add two integers and return the result as a string."""
        return str(a + b)

    return server


def _inject_garbage_into(target_audio: FakeAudioLayer, cfg: FramingConfig, seed: int) -> None:
    """Model an attacker's speaker broadcasting noise into a victim's mic.

    A rogue FrameLink (no SecureChannel, i.e. no valid HMAC envelope) is
    linked directly into `target_audio`'s receive queue and used to send an
    unsigned message. It has no return path for an ACK (the fake pair only
    wires the two legitimate peers together), so `send_message` always ends
    in `TransportError` after retries -- expected and ignored; the point is
    the injection itself, which happens before that error surfaces.
    """
    rogue_audio = FakeAudioLayer(random.Random(seed), name="attacker")
    rogue_audio._link(target_audio)
    rogue_link = FrameLink(rogue_audio, cfg, name="attacker")
    rogue_link.start(lambda *_: None)
    try:
        try:
            rogue_link.send_message(b"forged-garbage-that-is-not-a-valid-envelope")
        except TransportError:
            pass
    finally:
        rogue_link.stop()


async def _run_mcp_exchange(client_channel, server_channel, fastmcp_instance, *, inject=None):
    """Run a real ClientSession against a real FastMCP server, both bridged
    over `susurra_transport`. Returns (tool_names, add_tool, call_result).

    If `inject` is given, it's called (no args) after `list_tools()` and
    before `call_tool()`, to stage an attack mid-session.
    """
    async with susurra_transport(server_channel) as (server_read, server_write):
        async with susurra_transport(client_channel) as (client_read, client_write):
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    fastmcp_instance._mcp_server.run,
                    server_read,
                    server_write,
                    fastmcp_instance._mcp_server.create_initialization_options(),
                )

                async with ClientSession(client_read, client_write) as session:
                    await session.initialize()

                    tools = await session.list_tools()
                    names = [t.name for t in tools.tools]
                    add_tool = next(t for t in tools.tools if t.name == "add")

                    if inject is not None:
                        await anyio.to_thread.run_sync(inject)

                    result = await session.call_tool("add", {"a": 2, "b": 40})

                tg.cancel_scope.cancel()

    return names, add_tool, result


# ---------------------------------------------------------------------------
# 1. Full MCP exchange test (the centerpiece).
# ---------------------------------------------------------------------------


def test_full_mcp_exchange_over_sound():
    _, _, client_channel, server_channel = build_channel_pair()
    fastmcp_instance = make_test_server()

    names, add_tool, result = anyio.run(
        _run_mcp_exchange, client_channel, server_channel, fastmcp_instance
    )

    assert "add" in names
    assert add_tool.inputSchema["properties"]["a"]["type"] == "integer"
    assert add_tool.inputSchema["properties"]["b"]["type"] == "integer"
    assert result.content[0].text == "42"


# ---------------------------------------------------------------------------
# 2. Byte-identical delivery + compression actually applied on the wire.
# ---------------------------------------------------------------------------


def test_message_arrives_byte_identical_and_is_compressed(caplog):
    _, _, client_channel, server_channel = build_channel_pair()

    msg = types.JSONRPCMessage(
        types.JSONRPCRequest(jsonrpc="2.0", id=1, method="ping")
    )
    original_json = msg.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8")

    async def run():
        async with susurra_transport(server_channel) as (server_read, server_write):
            async with susurra_transport(client_channel) as (client_read, client_write):
                # This test bypasses ClientSession/Server entirely (it drives
                # the streams directly to isolate the pump paths), so unlike
                # the other tests here, nothing else takes ownership of
                # closing all four stream ends -- do that ourselves.
                async with client_read, client_write, server_read, server_write:
                    await client_write.send(SessionMessage(msg))
                    received = await server_read.receive()
                return received

    with caplog.at_level(logging.INFO, logger="susurra.transport"):
        received = anyio.run(run)

    assert isinstance(received, SessionMessage)
    received_json = received.message.model_dump_json(by_alias=True, exclude_none=True).encode(
        "utf-8"
    )
    assert received_json == original_json

    outbound_logs = [r for r in caplog.records if "outbound" in r.message.lower()]
    assert outbound_logs, "expected at least one outbound log line from susurra.transport"
    # Every logged outbound line must show the compressed size strictly
    # smaller than the uncompressed size -- proving wire.compress is really
    # applied (not a pass-through) for a realistic JSON-RPC message.
    assert any(
        record.args and record.args[1] < record.args[0]
        for record in outbound_logs
        if record.args and len(record.args) >= 2
    )


# ---------------------------------------------------------------------------
# 3. Garbage on the channel doesn't kill the session.
# ---------------------------------------------------------------------------


def test_garbage_injection_does_not_kill_session():
    cfg = fast_config()
    _, b_audio, client_channel, server_channel = build_channel_pair(cfg)
    fastmcp_instance = make_test_server()

    names, add_tool, result = anyio.run(
        functools.partial(
            _run_mcp_exchange,
            client_channel,
            server_channel,
            fastmcp_instance,
            inject=lambda: _inject_garbage_into(b_audio, cfg, seed=1234),
        )
    )

    assert "add" in names
    assert result.content[0].text == "42"


# ---------------------------------------------------------------------------
# 4. Clean shutdown: no dangling non-daemon threads, no hang.
# ---------------------------------------------------------------------------


def test_clean_shutdown_leaves_no_dangling_threads():
    before = {t.ident for t in threading.enumerate()}

    _, _, client_channel, server_channel = build_channel_pair()
    fastmcp_instance = make_test_server()
    anyio.run(_run_mcp_exchange, client_channel, server_channel, fastmcp_instance)

    deadline = time.monotonic() + 2.0
    after = {t.ident for t in threading.enumerate()}
    while after - before and time.monotonic() < deadline:
        time.sleep(0.05)
        after = {t.ident for t in threading.enumerate()}

    assert after - before == set(), "susurra_transport left dangling threads behind"


# ---------------------------------------------------------------------------
# 5. A validly-signed envelope whose plaintext fails wire.decompress/JSON
#    parsing is dropped-and-logged, never forwarded, and the session survives.
# ---------------------------------------------------------------------------


def test_signed_but_unparseable_inbound_is_dropped_and_logged(caplog):
    """This exercises the anti-poisoning drop branch in `_inbound_pump`
    directly: unlike `test_garbage_injection_does_not_kill_session` (which
    forges an unsigned envelope that SecureChannel itself rejects), here the
    envelope is genuinely authenticated -- real key, real role/direction,
    real counter -- so it passes SecureChannel and reaches the transport's
    inbound pump. Its plaintext is simply not something `wire.decompress`
    can parse (first byte isn't a valid flag), so it must be dropped and
    logged there, never forwarded to the session's read stream.
    """
    cfg = fast_config()
    _, _, client_channel, server_channel = build_channel_pair(cfg)

    async def run():
        async with susurra_transport(server_channel) as (server_read, server_write):
            # Drive the paired client channel directly (bypassing its own
            # susurra_transport) so we can hand it plaintext that would
            # never come from a real outbound pump -- just an
            # authenticated envelope carrying unparseable bytes.
            client_channel.start(lambda p: None)
            try:
                client_channel.send_message(b"not-a-valid-compressed-json-rpc-payload")
            finally:
                client_channel.stop()

            with anyio.move_on_after(0.5) as scope:
                await server_read.receive()
            assert scope.cancelled_caught, (
                "an unparseable inbound message must not be forwarded to the "
                "session's read stream"
            )

    with caplog.at_level(logging.WARNING, logger="susurra.transport"):
        anyio.run(run)

    drop_logs = [r for r in caplog.records if "dropping unparseable" in r.message.lower()]
    assert drop_logs, "expected a drop-and-log line for the unparseable message"
