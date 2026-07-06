"""Tests for `susurra.client`: `connect()` (the cold-side stack assembly)
and the `susurra-call` scripted CLI's argument parsing / median helper.

The full-stack test mirrors tests/test_server.py's pattern: a fake audio
pair (tests/fakes.py), short framing timeouts (tests/test_transport.py's
`fast_config`), mocked HTTP for the demo tools (no real network), with
`run_server` as the hot side and `susurra.client.connect` as the cold side
under test. No real audio device and no real network are ever touched.
"""

from __future__ import annotations

import functools

import anyio
import httpx

from susurra import demo_tools
from susurra.client import build_arg_parser, connect, median_rtt, parse_tool_arg
from susurra.security import derive_key
from susurra.server import run_server
from tests.fakes import make_fake_audio_pair
from tests.test_transport import fast_config

KEY = derive_key("susurra-client-test-secret")


def _mock_client_factory(handler):
    """Build a `_http_client_factory`-shaped callable backed by a MockTransport."""

    def factory() -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler))

    return factory


# ---------------------------------------------------------------------------
# 1. connect() end-to-end against the real demo server.
# ---------------------------------------------------------------------------


def test_connect_end_to_end(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"amount": "12345.67"}})

    monkeypatch.setattr(demo_tools, "_http_client_factory", _mock_client_factory(handler))

    cfg = fast_config()
    a_audio, b_audio = make_fake_audio_pair()

    async def scenario():
        async with anyio.create_task_group() as tg:
            tg.start_soon(functools.partial(run_server, b_audio, KEY, framing_config=cfg))

            async with connect(a_audio, KEY, framing_config=cfg) as session:
                tools = await session.list_tools()
                names = sorted(t.name for t in tools.tools)
                result = await session.call_tool("btc_price", {"currency": "usd"})

            tg.cancel_scope.cancel()

        return names, result

    names, result = anyio.run(scenario)

    assert names == ["btc_price", "weather"]
    assert result.content[0].text == "1 BTC = 12345.67 USD"


# ---------------------------------------------------------------------------
# 2. susurra-call argument parsing and the median-RTT helper.
# ---------------------------------------------------------------------------


def test_parse_tool_arg_coerces_int_float_str():
    assert parse_tool_arg("count=3") == ("count", 3)
    assert parse_tool_arg("ratio=3.5") == ("ratio", 3.5)
    assert parse_tool_arg("currency=usd") == ("currency", "usd")


def test_build_arg_parser_parses_tool_args_and_repeat():
    parser = build_arg_parser()
    args = parser.parse_args(
        ["btc_price", "--arg", "currency=usd", "--arg", "n=2", "--repeat", "3"]
    )
    assert args.tool == "btc_price"
    assert args.tool_args == [("currency", "usd"), ("n", 2)]
    assert args.repeat == 3


def test_build_arg_parser_defaults():
    parser = build_arg_parser()
    args = parser.parse_args([])
    assert args.tool is None
    assert args.tool_args == []
    assert args.repeat == 1
    assert isinstance(args.protocol, int)
    assert isinstance(args.volume, int)
    assert args.verbose is False


def test_median_rtt():
    assert median_rtt([1.0, 2.0, 3.0]) == 2.0
    assert median_rtt([1.0, 3.0]) == 2.0
