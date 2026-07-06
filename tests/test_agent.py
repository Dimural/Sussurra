"""Tests for `susurra.agent`: the tool-schema conversion helper and the
`run_agent` Messages-API loop.

No real network, no real audio, and no real Anthropic API call is ever
made. The Anthropic client is a hand-rolled stub built from `SimpleNamespace`
objects that mimic the Messages API response shape (`content` blocks with
`.type`/`.name`/`.input`/`.id`/`.text`, plus `stop_reason`) -- deliberately
not `unittest.mock.MagicMock`, so a shape mismatch between our code and the
real SDK would show up as an `AttributeError` here rather than being
swallowed by autospec magic. The MCP session side is the real thing: a
`connect()` session running over a fake audio pair against the real demo
server (mocked HTTP), same pattern as tests/test_client.py.
"""

from __future__ import annotations

import functools
from types import SimpleNamespace

import anyio
import httpx
import mcp.types as types

from susurra import demo_tools
from susurra.agent import mcp_tools_to_anthropic, run_agent
from susurra.client import connect
from susurra.security import derive_key
from susurra.server import run_server
from tests.fakes import make_fake_audio_pair
from tests.test_transport import fast_config

KEY = derive_key("susurra-agent-test-secret")


def _mock_client_factory(handler):
    def factory() -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler))

    return factory


def _text_block(text: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=text)


def _tool_use_block(id: str, name: str, input: dict) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", id=id, name=name, input=input)


class _StubMessages:
    """Stands in for `anthropic.Anthropic().messages`: `create()` pops the
    next scripted response and records every call's kwargs."""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._responses.pop(0)


class _StubAnthropicClient:
    def __init__(self, responses):
        self.messages = _StubMessages(responses)


class _AlwaysToolUseMessages:
    """Always answers with a tool_use block; used to test the max_turns
    guard against an unbounded loop."""

    def __init__(self):
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        n = len(self.calls)
        return SimpleNamespace(
            stop_reason="tool_use",
            content=[_tool_use_block(f"call_{n}", "btc_price", {})],
        )


class _AlwaysToolUseClient:
    def __init__(self):
        self.messages = _AlwaysToolUseMessages()


# ---------------------------------------------------------------------------
# 1. mcp_tools_to_anthropic
# ---------------------------------------------------------------------------


def test_mcp_tools_to_anthropic_converts_name_description_schema():
    tool = types.Tool(
        name="btc_price",
        description="Live BTC spot price from Coinbase.",
        inputSchema={"type": "object", "properties": {"currency": {"type": "string"}}},
    )

    converted = mcp_tools_to_anthropic([tool])

    assert converted == [
        {
            "name": "btc_price",
            "description": "Live BTC spot price from Coinbase.",
            "input_schema": {"type": "object", "properties": {"currency": {"type": "string"}}},
        }
    ]


# ---------------------------------------------------------------------------
# 2. run_agent: the full loop, over the real fake-audio stack.
# ---------------------------------------------------------------------------


def test_run_agent_full_loop_calls_tool_then_answers(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"amount": "12345.67"}})

    monkeypatch.setattr(demo_tools, "_http_client_factory", _mock_client_factory(handler))

    expected_result = "1 BTC = 12345.67 USD"

    stub = _StubAnthropicClient(
        [
            SimpleNamespace(
                stop_reason="tool_use",
                content=[_tool_use_block("call_1", "btc_price", {"currency": "usd"})],
            ),
            SimpleNamespace(
                stop_reason="end_turn",
                content=[_text_block(f"The current BTC price is {expected_result}.")],
            ),
        ]
    )

    cfg = fast_config()
    a_audio, b_audio = make_fake_audio_pair()

    async def scenario():
        async with anyio.create_task_group() as tg:
            tg.start_soon(functools.partial(run_server, b_audio, KEY, framing_config=cfg))

            async with connect(a_audio, KEY, framing_config=cfg) as session:
                answer = await run_agent(
                    session,
                    "what is the current btc price?",
                    anthropic_client=stub,
                    model="claude-sonnet-5",
                )

            tg.cancel_scope.cancel()

        return answer

    answer = anyio.run(scenario)

    assert expected_result in answer
    assert len(stub.messages.calls) == 2

    second_call_messages = stub.messages.calls[1]["messages"]
    tool_result_turn = second_call_messages[-1]
    assert tool_result_turn["role"] == "user"
    tool_result_block = tool_result_turn["content"][0]
    assert tool_result_block["type"] == "tool_result"
    assert tool_result_block["tool_use_id"] == "call_1"
    assert tool_result_block["content"] == expected_result


# ---------------------------------------------------------------------------
# 3. max_turns guard.
# ---------------------------------------------------------------------------


def test_run_agent_stops_after_max_turns(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"amount": "1"}})

    monkeypatch.setattr(demo_tools, "_http_client_factory", _mock_client_factory(handler))

    stub = _AlwaysToolUseClient()

    cfg = fast_config()
    a_audio, b_audio = make_fake_audio_pair()

    async def scenario():
        async with anyio.create_task_group() as tg:
            tg.start_soon(functools.partial(run_server, b_audio, KEY, framing_config=cfg))

            async with connect(a_audio, KEY, framing_config=cfg) as session:
                answer = await run_agent(
                    session,
                    "loop forever?",
                    anthropic_client=stub,
                    model="claude-sonnet-5",
                    max_turns=3,
                )

            tg.cancel_scope.cancel()

        return answer

    answer = anyio.run(scenario)

    assert len(stub.messages.calls) == 3
    assert isinstance(answer, str) and answer
