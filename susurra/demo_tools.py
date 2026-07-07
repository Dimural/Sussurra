"""Demo tools for the "hot" (online) side of the Susurra demo.

Exactly two read-only, live-data tools are exposed: `btc_price` (Coinbase
spot price) and `weather` (Open-Meteo current conditions). Nothing here
touches audio, framing, security, or the transport bridge -- `build_demo_server`
returns a plain `FastMCP` instance that `susurra.server` plugs into the sound
stack. That separation is the point (plan section 6.6's generality proof):
this module was written, and the second tool (`weather`) was added after the
first (`btc_price`), with *zero* changes to transport/framing/security/audio
-- the stack below only ever sees opaque JSON-RPC bytes, never tool-specific
logic.

Every byte a tool's description or result contributes has to fly over sound
(~60 ms/byte), so tool docstrings are one short sentence and results are
short, plain strings (well under 100 bytes) rather than JSON blobs.

Outbound HTTPS fetches are logged at INFO on `susurra.tools` -- one line
before the request, one after with the fetched value -- so a demo observer
can see live data really being fetched, not a canned response.

Testability without the real network: fetches go through a client built by
the module-level `_http_client_factory` (returns an `httpx.Client`), which
tests monkeypatch to inject `httpx.MockTransport`.
"""

from __future__ import annotations

import functools
import logging
import re
from typing import Callable

import anyio
import httpx
from mcp.server.fastmcp import FastMCP

logger = logging.getLogger("susurra.tools")

_HTTP_TIMEOUT_S = 10.0
_MAX_ERROR_LEN = 80

# A currency code is an ISO-4217-shaped 3-letter contract; anything else is
# rejected outright rather than interpolated into the Coinbase URL unescaped
# (currency.upper() previously went straight into an f-string).
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


def _default_http_client() -> httpx.Client:
    return httpx.Client(timeout=_HTTP_TIMEOUT_S)


# Tests monkeypatch this to return a client backed by `httpx.MockTransport`,
# so no test ever touches the real network.
_http_client_factory: Callable[[], httpx.Client] = _default_http_client


def _short_error(exc: Exception) -> str:
    """Format an exception as a short, wire-cheap error string."""
    text = f"error: {exc}"
    return text if len(text) <= _MAX_ERROR_LEN else text[: _MAX_ERROR_LEN - 3] + "..."


async def _fetch_json(url: str) -> dict:
    """Fetch `url` as JSON on a worker thread (httpx.Client is blocking)."""
    logger.info("fetching %s", url)

    def _do() -> dict:
        with _http_client_factory() as client:
            response = client.get(url)
            response.raise_for_status()
            return response.json()

    return await anyio.to_thread.run_sync(_do)


# ---------------------------------------------------------------------------
# Tools.
# ---------------------------------------------------------------------------


async def btc_price(currency: str = "USD") -> str:
    """Live BTC spot price from Coinbase."""
    currency = currency.upper()
    if not _CURRENCY_RE.match(currency):
        return f"error: currency must be a 3-letter code, got {currency!r}"
    url = f"https://api.coinbase.com/v2/prices/BTC-{currency}/spot"
    try:
        data = await _fetch_json(url)
        amount = data["data"]["amount"]
    except Exception as exc:  # noqa: BLE001 - must never crash the server
        logger.warning("btc_price fetch failed: %s", exc)
        return _short_error(exc)

    result = f"1 BTC = {amount} {currency}"
    logger.info("btc_price -> %s", result)
    return result


async def weather(latitude: float, longitude: float) -> str:
    """Live current temperature and wind speed for coordinates."""
    url = (
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={latitude}&longitude={longitude}&current_weather=true"
    )
    try:
        data = await _fetch_json(url)
        current = data["current_weather"]
        temperature = current["temperature"]
        windspeed = current["windspeed"]
    except Exception as exc:  # noqa: BLE001 - must never crash the server
        logger.warning("weather fetch failed: %s", exc)
        return _short_error(exc)

    result = f"{temperature}°C, wind {windspeed} km/h"
    logger.info("weather -> %s", result)
    return result


# ---------------------------------------------------------------------------
# Human-in-the-loop approval gate.
# ---------------------------------------------------------------------------


def _with_approval(fn: Callable) -> Callable:
    """Wrap an async tool function so the operator must approve each call.

    Prints the tool name and arguments, then blocks (off the event loop, via
    `anyio.to_thread.run_sync(input, ...)`) for an operator keypress: empty
    input or 'y' proceeds to the real fetch; anything starting with 'n'
    short-circuits with `"denied by operator"` and never calls `fn`.

    Applied once at registration time in `build_demo_server` so the approval
    logic exists in exactly one place, not duplicated per tool.
    """

    @functools.wraps(fn)
    async def wrapped(**kwargs) -> str:
        print(f"[susurra] approve tool call: {fn.__name__}({kwargs!r})")
        answer = await anyio.to_thread.run_sync(input, "approve? [Y/n] ")
        answer = answer.strip().lower()
        if answer.startswith("n"):
            logger.info("operator denied %s", fn.__name__)
            return "denied by operator"
        return await fn(**kwargs)

    return wrapped


def build_demo_server(require_approval: bool = False) -> FastMCP:
    """Build the "susurra-demo" FastMCP server exposing exactly two tools.

    `require_approval=True` gates both tools behind an operator keypress
    (see `_with_approval`) before any HTTPS fetch happens.
    """
    server = FastMCP("susurra-demo")

    gate = _with_approval if require_approval else (lambda fn: fn)

    server.tool()(gate(btc_price))
    server.tool()(gate(weather))

    return server
