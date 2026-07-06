"""The AI agent loop: Claude decides to call tools that flow over sound.

Where `susurra.client` proves a scripted, no-AI client can drive a session
over the sound stack, this module closes the plan's Phase 4 loop for real:
Claude (via the Anthropic Messages API) is given the demo tools' schemas,
decides on its own whether a tool call is needed to answer the question, and
if so the call is dispatched through the very same `mcp.ClientSession` that
`susurra.client.connect()` builds -- so "the tool call" really does travel
acoustically, ACK/NACK and all, in the middle of an ordinary chat turn.

`run_agent` uses the Messages API directly (not the higher-level streaming
helpers) so the tool-result plumbing is fully visible. The Anthropic client
is *synchronous* (`anthropic.Anthropic`), and calling it blocks on network
I/O for as long as a large model takes to think -- calling it directly from
the event loop that is also pumping the acoustic transport would stall
audio I/O for the duration, so every `messages.create(...)` call is pushed
onto a worker thread via `anyio.to_thread.run_sync`.
"""

from __future__ import annotations

import argparse
import functools
import os
import sys

import anyio

from susurra.audio import AudioLayer
from susurra.client import connect
from susurra.console import add_audio_args, build_audio, configure_logging, load_secret_or_exit
from susurra.security import derive_key

DEFAULT_MODEL = "claude-sonnet-5"

SYSTEM_PROMPT = (
    "You have access to tools, but every tool call travels over an acoustic "
    "modem link and is extremely slow (it can take many seconds to complete). "
    "Call a tool at most once, and only if you genuinely need live data to "
    "answer the question; otherwise answer directly from what you already "
    "know."
)


def mcp_tools_to_anthropic(tools) -> list[dict]:
    """Convert `mcp.types.Tool` entries to Anthropic tool-schema dicts.

    MCP tools carry `name` / `description` / `inputSchema`; the Anthropic
    Messages API wants `name` / `description` / `input_schema` -- same
    shape, different key for the schema.
    """
    return [
        {
            "name": tool.name,
            "description": tool.description or "",
            "input_schema": tool.inputSchema,
        }
        for tool in tools
    ]


def _text_of(content_blocks) -> str:
    """Join the `text` blocks of a content-block list into one string."""
    parts = [block.text for block in content_blocks if getattr(block, "type", None) == "text"]
    return "\n".join(parts)


def _tool_result_text(result) -> str:
    """Extract the text content of an `mcp.types.CallToolResult`."""
    parts = [block.text for block in result.content if getattr(block, "type", None) == "text"]
    return "\n".join(parts) if parts else ""


async def run_agent(
    session,
    question: str,
    *,
    anthropic_client,
    model: str,
    max_turns: int = 6,
) -> str:
    """Answer `question`, letting Claude call MCP tools over `session`.

    1. `list_tools()` over the session (over sound!) and convert them to
       Anthropic's tool-schema shape.
    2. Loop the Messages API, at most `max_turns` times: each call is run on
       a worker thread so the acoustic transport's event loop keeps pumping.
    3. `stop_reason == "tool_use"`: for every `tool_use` block, print a
       progress line, dispatch `session.call_tool(name, input)` (over
       sound), and turn the result into a `tool_result` block for the next
       turn.
    4. Anything else: the model is done: return its text.

    `max_turns` is a hard guard against a model that keeps asking for tools
    forever; on exhaustion, a plain message is returned instead of hanging.
    """
    tools_result = await session.list_tools()
    tools = mcp_tools_to_anthropic(tools_result.tools)

    messages: list[dict] = [{"role": "user", "content": question}]

    for _ in range(max_turns):
        response = await anyio.to_thread.run_sync(
            functools.partial(
                anthropic_client.messages.create,
                model=model,
                max_tokens=1024,
                system=SYSTEM_PROMPT,
                messages=messages,
                tools=tools,
            )
        )

        if response.stop_reason != "tool_use":
            return _text_of(response.content)

        messages.append({"role": "assistant", "content": response.content})

        tool_result_blocks = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            print(f"[susurra-agent] calling {block.name} over sound...")
            result = await session.call_tool(block.name, block.input)
            tool_result_blocks.append(
                {
                    "type": "tool_result",
                    "tool_use_id": block.id,
                    "content": _tool_result_text(result),
                }
            )

        messages.append({"role": "user", "content": tool_result_blocks})

    return (
        "(gave up after the maximum number of tool-call turns without a "
        "final answer)"
    )


# ---------------------------------------------------------------------------
# susurra-agent console entry point.
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    """The `susurra-agent` argument parser (factored out for testing)."""
    parser = argparse.ArgumentParser(
        prog="susurra-agent",
        description="Ask Claude a question; it may call susurra-server tools over sound.",
    )
    parser.add_argument("question", help="the question to ask")
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Anthropic model id (default: {DEFAULT_MODEL})",
    )
    add_audio_args(parser)
    return parser


async def _run(audio: AudioLayer, key: bytes, question: str, anthropic_client, model: str) -> str:
    async with connect(audio, key, client_name="susurra-agent") as session:
        return await run_agent(session, question, anthropic_client=anthropic_client, model=model)


def main() -> None:
    """Console entry point: `susurra-agent`."""
    import anthropic

    args = build_arg_parser().parse_args()
    configure_logging(args.verbose)

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        print("susurra-agent: set the ANTHROPIC_API_KEY environment variable.", file=sys.stderr)
        raise SystemExit(1)

    secret = load_secret_or_exit("susurra-agent")
    key = derive_key(secret)
    audio = build_audio(args)
    anthropic_client = anthropic.Anthropic(api_key=api_key)

    print(f"susurra-agent: asking {args.model} (tools reachable over sound)")

    try:
        answer = anyio.run(functools.partial(_run, audio, key, args.question, anthropic_client, args.model))
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return

    print("\n=== answer " + "=" * 40)
    print(answer)


if __name__ == "__main__":
    main()
