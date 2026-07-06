"""Wire compression layer: shrink MCP JSON-RPC messages for sound transport.

This module compresses JSON-RPC messages by replacing common MCP boilerplate
phrases with single-byte tokens. Since valid JSON never contains raw control
bytes (0x01–0x1F), these bytes are safe to use as substitution tokens.

The phrase table is module-level and fixed: changing it breaks wire
compatibility between versions. Both ends of the sound channel must run
identical versions of this code to decompress correctly.
"""

from __future__ import annotations


# Phrase table: 22 common MCP/JSON-RPC boilerplate strings (as bytes).
# Order in this tuple is the wire format; token for phrase[i] is 0x01 + i.
# Tokens 0x01–0x16 (22 tokens) encode phrases 0–21.
# NEVER add, remove, or reorder entries — it breaks wire compatibility.
PHRASES: tuple[bytes, ...] = (
    b'"jsonrpc":"2.0","id":',
    b'"jsonrpc":"2.0",',
    b'"method":"initialize","params":{',
    b'"method":"notifications/initialized"',
    b'"method":"tools/list"',
    b'"method":"tools/call","params":{"name":"',
    b'"protocolVersion":"',
    b'"capabilities":{',
    b'"clientInfo":{"name":"',
    b'"serverInfo":{"name":"',
    b'"version":"',
    b'"result":{',
    b'"tools":[{"name":"',
    b'"description":"',
    b'"inputSchema":{"type":"object","properties":{',
    b'"required":[',
    b'"type":"string"',
    b'"type":"object"',
    b'"arguments":{',
    b'"content":[{"type":"text","text":"',
    b'"isError":false',
    b'"title":"',
)

# Precompute token bytes for each phrase: token = 0x01 + index
_TOKENS = bytes(0x01 + i for i in range(len(PHRASES)))

# Precompute mapping from token byte to phrase for decompression
_TOKEN_TO_PHRASE = {_TOKENS[i]: PHRASES[i] for i in range(len(PHRASES))}

# Substitution order for compress: longest phrase first, so overlapping
# phrases resolve deterministically (e.g. phrase 0 contains phrase 1 as a
# prefix; the longer one must win). This is a sorted *view* only — PHRASES
# itself keeps its tuple order because that order is the wire format.
_PHRASES_BY_LENGTH: tuple[tuple[bytes, int], ...] = tuple(
    sorted(
        ((PHRASES[i], _TOKENS[i]) for i in range(len(PHRASES))),
        key=lambda pair: len(pair[0]),
        reverse=True,
    )
)


def compress(data: bytes) -> bytes:
    """Compress JSON-RPC message by replacing boilerplate phrases.

    Returns a 1-byte flag followed by the compressed body:
    - Flag 0x01: body contains substituted phrases (tokens in place of originals)
    - Flag 0x00: body is raw (fallback used if input has control bytes or
                 substitution wouldn't shrink the data)

    The flag byte is always present; total size is 1 + len(body).
    Never expands the message beyond len(data) + 1 bytes.
    """
    # Check for control bytes in input: if present, use raw fallback
    # (they would be ambiguous with token bytes after substitution)
    for byte in data:
        if 0x01 <= byte <= 0x1F:
            # Control byte found: use raw fallback
            return bytes([0x00]) + data

    # Try substitution: replace phrases with tokens, longest phrase first
    body = data
    for phrase, token in _PHRASES_BY_LENGTH:
        body = body.replace(phrase, bytes([token]))

    # Check if substitution actually saved space (strictly shrinks)
    if len(body) < len(data):
        # Substitution shrank the data
        return bytes([0x01]) + body
    else:
        # Substitution didn't shrink it; use raw fallback
        return bytes([0x00]) + data


def decompress(data: bytes) -> bytes:
    """Decompress a message that was compressed by compress().

    Raises ValueError if input is empty or has an unknown flag byte.
    """
    if not data:
        raise ValueError("decompress: empty input")

    flag = data[0]

    if flag == 0x00:
        # Raw fallback: body is verbatim
        return data[1:]
    elif flag == 0x01:
        # Substitution: replace each token byte with its phrase
        body = data[1:]
        for token, phrase in _TOKEN_TO_PHRASE.items():
            body = body.replace(bytes([token]), phrase)
        return body
    else:
        raise ValueError(f"decompress: unknown flag byte 0x{flag:02x}")
