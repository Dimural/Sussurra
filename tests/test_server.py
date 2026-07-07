"""Tests for `susurra.demo_tools` and `susurra.server`: the hot-side demo
MCP tools, their human-in-the-loop approval gate, and the full stack
assembled by `run_server` / `build_arg_parser`.

No test here touches the real network (all HTTP goes through
`httpx.MockTransport` via a monkeypatched `demo_tools._http_client_factory`)
or real audio (the full-stack test uses `tests/fakes.py`'s fake audio pair,
same pattern as tests/test_transport.py).
"""

from __future__ import annotations

import functools

import anyio
import httpx
from mcp import ClientSession

from susurra import demo_tools
from susurra.demo_tools import build_demo_server
from susurra.framing import FrameLink
from susurra.security import ROLE_CLIENT, SecureChannel, derive_key
from susurra.server import build_arg_parser, run_server
from susurra.transport import susurra_transport
from tests.fakes import make_fake_audio_pair
from tests.test_transport import fast_config

KEY = derive_key("susurra-server-test-secret")


def _mock_client_factory(handler):
    """Build a `_http_client_factory`-shaped callable backed by a MockTransport."""

    def factory() -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler))

    return factory


def _counting_handler(response_builder):
    """Wrap a handler so tests can assert how many requests actually fired."""
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return response_builder(request)

    return handler, calls


# ---------------------------------------------------------------------------
# 1. Tool unit tests (mocked HTTP).
# ---------------------------------------------------------------------------


def test_btc_price_formats_coinbase_response(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v2/prices/BTC-USD/spot"
        return httpx.Response(200, json={"data": {"amount": "67890.12", "base": "BTC"}})

    monkeypatch.setattr(demo_tools, "_http_client_factory", _mock_client_factory(handler))

    result = anyio.run(demo_tools.btc_price, "usd")
    assert result == "1 BTC = 67890.12 USD"


def test_weather_formats_open_meteo_response(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["latitude"] == "52.5"
        assert request.url.params["longitude"] == "13.4"
        return httpx.Response(
            200, json={"current_weather": {"temperature": 14.2, "windspeed": 8.0}}
        )

    monkeypatch.setattr(demo_tools, "_http_client_factory", _mock_client_factory(handler))

    result = anyio.run(demo_tools.weather, 52.5, 13.4)
    assert result == "14.2°C, wind 8.0 km/h"


def test_btc_price_rejects_malformed_currency_no_request_made(monkeypatch):
    def factory() -> httpx.Client:
        raise AssertionError("no HTTP request should be made for a bad currency code")

    # Validation must short-circuit before any fetch; an assert-if-called
    # factory is a belt-and-braces guard against a currency string like
    # "usd/evil" or "USD;DROP" ever reaching the interpolated URL.
    monkeypatch.setattr(demo_tools, "_http_client_factory", factory)

    for bad in ("US", "USDD", "12A", "usd/evil", "USD;DROP", ""):
        result = anyio.run(demo_tools.btc_price, bad)
        assert result.startswith("error:")
        assert "currency" in result


def test_btc_price_http_error_returns_error_string_not_raise(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "boom"})

    monkeypatch.setattr(demo_tools, "_http_client_factory", _mock_client_factory(handler))

    result = anyio.run(demo_tools.btc_price)
    assert result.startswith("error:")


def test_weather_connect_error_returns_error_string_not_raise(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host", request=request)

    monkeypatch.setattr(demo_tools, "_http_client_factory", _mock_client_factory(handler))

    result = anyio.run(demo_tools.weather, 0.0, 0.0)
    assert result.startswith("error:")


# ---------------------------------------------------------------------------
# 2. Approval gate.
# ---------------------------------------------------------------------------


def test_approval_denied_skips_the_fetch(monkeypatch):
    handler, calls = _counting_handler(
        lambda request: httpx.Response(200, json={"data": {"amount": "1"}})
    )
    monkeypatch.setattr(demo_tools, "_http_client_factory", _mock_client_factory(handler))
    monkeypatch.setattr("builtins.input", lambda *a, **k: "n")

    wrapped = demo_tools._with_approval(demo_tools.btc_price)
    result = anyio.run(functools.partial(wrapped, currency="USD"))

    assert result == "denied by operator"
    assert calls["count"] == 0


def test_approval_empty_or_y_runs_the_fetch(monkeypatch):
    for answer in ("", "y", "Y"):
        handler, calls = _counting_handler(
            lambda request: httpx.Response(200, json={"data": {"amount": "1"}})
        )
        monkeypatch.setattr(demo_tools, "_http_client_factory", _mock_client_factory(handler))
        monkeypatch.setattr("builtins.input", lambda *a, _answer=answer, **k: _answer)

        wrapped = demo_tools._with_approval(demo_tools.btc_price)
        result = anyio.run(functools.partial(wrapped, currency="USD"))

        assert result == "1 BTC = 1 USD"
        assert calls["count"] == 1


# ---------------------------------------------------------------------------
# 3. Full hot-side stack: run_server on fake audio, a stock ClientSession
#    on the other end, over susurra_transport.
# ---------------------------------------------------------------------------


def test_full_hot_side_stack_serves_the_demo_tools(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"amount": "67890.12"}})

    monkeypatch.setattr(demo_tools, "_http_client_factory", _mock_client_factory(handler))

    cfg = fast_config()
    a_audio, b_audio = make_fake_audio_pair()
    client_channel = SecureChannel(
        FrameLink(a_audio, cfg, name="client"), KEY, role=ROLE_CLIENT, name="client"
    )

    async def scenario():
        async with susurra_transport(client_channel) as (client_read, client_write):
            async with anyio.create_task_group() as tg:
                tg.start_soon(functools.partial(run_server, b_audio, KEY, framing_config=cfg))

                async with ClientSession(client_read, client_write) as session:
                    await session.initialize()

                    tools = await session.list_tools()
                    names = sorted(t.name for t in tools.tools)

                    result = await session.call_tool("btc_price", {"currency": "usd"})

                tg.cancel_scope.cancel()

        return names, result

    names, result = anyio.run(scenario)

    assert names == ["btc_price", "weather"]
    assert result.content[0].text == "1 BTC = 67890.12 USD"


def test_build_demo_server_exposes_only_the_two_tools():
    server = build_demo_server()
    tool_names = sorted(server._tool_manager._tools.keys())
    assert tool_names == ["btc_price", "weather"]


def test_approval_wrapped_tools_still_expose_real_input_schema():
    """`_with_approval` wraps each tool in `async def wrapped(**kwargs)`, and
    relies on `functools.wraps` setting `__wrapped__` so `inspect.signature`
    (which FastMCP uses to build `inputSchema`) follows through to the real
    function's parameters. If that ever regressed (e.g. an SDK change
    stopped following `__wrapped__`, or the wrapper's own signature were
    used instead), every tool behind `require_approval=True` would silently
    degrade to a generic kwargs blob instead of its real schema -- exactly
    the kind of thing an LLM agent depends on to know what arguments a tool
    takes. Runs over the full fake stack so it's `list_tools()` as an actual
    client would see it, not just `build_demo_server` inspected directly.
    """
    cfg = fast_config()
    a_audio, b_audio = make_fake_audio_pair()
    client_channel = SecureChannel(
        FrameLink(a_audio, cfg, name="client"), KEY, role=ROLE_CLIENT, name="client"
    )

    async def scenario():
        async with susurra_transport(client_channel) as (client_read, client_write):
            async with anyio.create_task_group() as tg:
                tg.start_soon(
                    functools.partial(
                        run_server, b_audio, KEY, require_approval=True, framing_config=cfg
                    )
                )

                async with ClientSession(client_read, client_write) as session:
                    await session.initialize()
                    tools = await session.list_tools()

                tg.cancel_scope.cancel()

        return {t.name: t.inputSchema for t in tools.tools}

    schemas = anyio.run(scenario)

    assert set(schemas.keys()) == {"btc_price", "weather"}
    # Real per-tool parameter names, not a generic **kwargs blob.
    assert set(schemas["btc_price"]["properties"].keys()) == {"currency"}
    assert schemas["btc_price"]["properties"]["currency"]["type"] == "string"
    assert set(schemas["weather"]["properties"].keys()) == {"latitude", "longitude"}
    assert schemas["weather"]["properties"]["latitude"]["type"] == "number"
    assert schemas["weather"]["properties"]["longitude"]["type"] == "number"


# ---------------------------------------------------------------------------
# 4. CLI arg parsing.
# ---------------------------------------------------------------------------


def test_build_arg_parser_maps_flags():
    parser = build_arg_parser()

    args = parser.parse_args(["--approve", "--protocol", "3", "--volume", "15", "-v"])
    assert args.approve is True
    assert args.protocol == 3
    assert args.volume == 15
    assert args.verbose is True


def test_build_arg_parser_defaults():
    parser = build_arg_parser()

    args = parser.parse_args([])
    assert args.approve is False
    assert args.verbose is False
    assert isinstance(args.protocol, int)
    assert isinstance(args.volume, int)
