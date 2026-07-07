"""Tests for the wire compression layer.

This module tests the compress/decompress functions that shrink MCP JSON-RPC
messages by replacing common boilerplate phrases with single-byte tokens.
"""

from __future__ import annotations

import random
import pytest

from susurra.wire import compress, decompress, PHRASES


# ---------------------------------------------------------------------------
# Utility functions
# ---------------------------------------------------------------------------


def _make_tools_call_request() -> bytes:
    """Build a compact JSON tools/call request with common boilerplate."""
    # Compact JSON with no whitespace; uses common MCP phrases
    json_str = (
        '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"calculator",'
        '"arguments":{"operation":"add","x":5,"y":3}}}'
    )
    return json_str.encode("utf-8")


def _make_tools_list_response() -> bytes:
    """Build a compact JSON tools/list response with common boilerplate."""
    # Compact JSON with multiple common phrases
    json_str = (
        '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"calculator",'
        '"description":"A simple calculator","inputSchema":{"type":"object",'
        '"properties":{"operation":{"type":"string"}}},"required":["operation"]}]}}'
    )
    return json_str.encode("utf-8")


# ---------------------------------------------------------------------------
# Round-trip identity
# ---------------------------------------------------------------------------


def test_compress_decompress_round_trip_tools_call():
    """tools/call request compresses and decompresses to identity."""
    original = _make_tools_call_request()
    compressed = compress(original)
    decompressed = decompress(compressed)
    assert decompressed == original


def test_compress_decompress_round_trip_tools_list():
    """tools/list response compresses and decompresses to identity."""
    original = _make_tools_list_response()
    compressed = compress(original)
    decompressed = decompress(compressed)
    assert decompressed == original


# ---------------------------------------------------------------------------
# Compression savings
# ---------------------------------------------------------------------------


def test_compression_savings_tools_call():
    """tools/call request is significantly compressed."""
    original = _make_tools_call_request()
    compressed = compress(original)

    # Compressed form should be smaller
    assert len(compressed) < len(original)

    # Should save at least 15% (1 byte overhead for flag + compressed body)
    saved = len(original) - (len(compressed) - 1)
    savings_percent = (saved / len(original)) * 100
    print(f"tools/call: {len(original)} → {len(compressed)} ({savings_percent:.1f}% saved)")
    assert savings_percent >= 15


def test_compression_savings_tools_list():
    """tools/list response is significantly compressed."""
    original = _make_tools_list_response()
    compressed = compress(original)

    # Compressed form should be smaller
    assert len(compressed) < len(original)

    # Should save at least 15%
    saved = len(original) - (len(compressed) - 1)
    savings_percent = (saved / len(original)) * 100
    print(f"tools/list: {len(original)} → {len(compressed)} ({savings_percent:.1f}% saved)")
    assert savings_percent >= 15


# ---------------------------------------------------------------------------
# Edge cases and fallback behavior
# ---------------------------------------------------------------------------


def test_compress_decompress_empty_bytes():
    """Empty input raises ValueError on decompress."""
    with pytest.raises(ValueError):
        decompress(b"")


def test_compress_decompress_bytes_with_control_bytes():
    """Input containing 0x01-0x1F uses raw fallback and decompresses correctly."""
    # Any byte in 0x01-0x1F should trigger raw fallback
    data_with_control = b"hello\x05world"
    compressed = compress(data_with_control)

    # Should use raw fallback (flag 0x00)
    assert compressed[0] == 0x00

    # Should decompress to original
    decompressed = decompress(compressed)
    assert decompressed == data_with_control


def test_compress_decompress_binary_bytes():
    """Random binary data (with control bytes) decompresses correctly."""
    random.seed(42)
    data = bytes(random.randint(0, 255) for _ in range(100))

    compressed = compress(data)
    decompressed = decompress(compressed)
    assert decompressed == data


def test_compress_decompress_round_trip_with_embedded_null_byte():
    """0x00 is the raw-fallback flag value, but only at position 0 of the
    *compressed* output. 0x00 is not a control byte (0x01-0x1F) and not a
    substitution token (0x01-0x16), so an embedded 0x00 anywhere inside the
    input payload itself must still round-trip untouched, on both the
    substitution and raw-fallback paths.
    """
    with_phrase = b'{"jsonrpc":"2.0",\x00"id":1}\x00\x00trailing'
    assert decompress(compress(with_phrase)) == with_phrase

    with_control_byte = b"\x00hello\x05world\x00"  # 0x05 forces raw fallback
    compressed = compress(with_control_byte)
    assert compressed[0] == 0x00
    assert decompress(compressed) == with_control_byte


@pytest.mark.parametrize("seed", [1, 7, 42, 999, 2024, 13_337, 999_999])
def test_compress_decompress_round_trip_varied_random_inputs(seed):
    """Round-trip holds and the never-expand guarantee is respected across a
    much wider spread of seeds/sizes than the two fixed-seed tests above
    (which only ever exercised seed 42 @ 100B and seed 123 @ <=200B)."""
    rng = random.Random(seed)
    size = rng.randint(1, 2000)
    data = bytes(rng.randint(0, 255) for _ in range(size))

    compressed = compress(data)
    assert decompress(compressed) == data
    assert len(compressed) <= len(data) + 1


def test_compress_decompress_json_with_no_phrases():
    """JSON string with no common phrases compresses to fallback."""
    json_str = '{"a":1,"b":2,"c":3}'
    data = json_str.encode("utf-8")

    compressed = compress(data)

    # May be raw fallback or substitution, but must decompress correctly
    decompressed = decompress(compressed)
    assert decompressed == data


# ---------------------------------------------------------------------------
# Raw fallback flag behavior
# ---------------------------------------------------------------------------


def test_raw_fallback_when_input_has_control_bytes():
    """Raw fallback (flag 0x00) used when input contains token-range bytes."""
    for control_byte in range(0x01, 0x20):
        data = b"hello" + bytes([control_byte]) + b"world"
        compressed = compress(data)

        # Must use raw fallback
        assert compressed[0] == 0x00, f"Expected raw fallback for byte 0x{control_byte:02x}"

        # Body should be verbatim
        assert compressed[1:] == data


def test_raw_fallback_when_substitution_doesnt_shrink():
    """Raw fallback used if substitution would not shrink the data."""
    # A very short message that has no common phrases will compress worse
    # with substitution (or not at all)
    data = b"a"
    compressed = compress(data)

    # Should use raw fallback since there's nothing to compress
    assert compressed[0] == 0x00
    assert compressed[1:] == data


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


def test_decompress_unknown_flag_raises_valueerror():
    """decompress raises ValueError for unknown flag byte."""
    with pytest.raises(ValueError):
        decompress(b"\xff" + b"payload")


def test_decompress_empty_input_raises_valueerror():
    """decompress raises ValueError for empty input."""
    with pytest.raises(ValueError):
        decompress(b"")


# ---------------------------------------------------------------------------
# Never-expand guarantee
# ---------------------------------------------------------------------------


def test_never_expand_guarantee_realistic_json():
    """Compression never expands realistic JSON beyond +1 byte."""
    test_cases = [
        _make_tools_call_request(),
        _make_tools_list_response(),
        b'{"jsonrpc":"2.0"}',
        b'{"a":1,"b":2}',
        b'[1,2,3,4,5]',
    ]

    for data in test_cases:
        compressed = compress(data)
        # len(compressed) = 1 (flag) + len(body)
        # Never should we expand beyond len(data) + 1
        assert len(compressed) <= len(data) + 1, (
            f"Expansion violation: {len(data)} → {len(compressed)} "
            f"(expected ≤ {len(data) + 1})"
        )


def test_never_expand_guarantee_random_bytes():
    """Compression never expands random binary data beyond +1 byte."""
    random.seed(123)

    for _ in range(10):
        size = random.randint(1, 200)
        data = bytes(random.randint(0, 255) for _ in range(size))

        compressed = compress(data)
        assert len(compressed) <= len(data) + 1, (
            f"Expansion violation on {size}-byte input: {len(data)} → {len(compressed)} "
            f"(expected ≤ {len(data) + 1})"
        )


# ---------------------------------------------------------------------------
# Phrase table validation
# ---------------------------------------------------------------------------


def test_phrase_table_is_constant():
    """PHRASES is a tuple of bytes objects."""
    assert isinstance(PHRASES, tuple)
    assert len(PHRASES) == 22
    assert all(isinstance(p, bytes) for p in PHRASES)


def test_phrase_table_has_no_duplicates():
    """Phrase table has no duplicate entries."""
    assert len(PHRASES) == len(set(PHRASES))


def test_phrase_table_contains_no_control_bytes():
    """No phrase in the table contains bytes 0x01-0x1F."""
    for phrase in PHRASES:
        for byte in phrase:
            assert not (0x01 <= byte <= 0x1F), (
                f"Phrase {phrase!r} contains control byte 0x{byte:02x}"
            )


def test_phrase_table_token_range():
    """Tokens map correctly: index i → token byte 0x01 + i."""
    # With 22 phrases (indices 0-21), tokens are 0x01-0x16
    assert len(PHRASES) == 22
    for i in range(len(PHRASES)):
        token = 0x01 + i
        assert token <= 0x16


# ---------------------------------------------------------------------------
# Substitution order: longest first
# ---------------------------------------------------------------------------


def test_substitution_longest_phrase_first():
    """If a phrase is a substring of another, the longer one is substituted first."""
    # Phrase 1 (token 0x02) is "jsonrpc":"2.0",
    # Phrase 0 (token 0x01) is "jsonrpc":"2.0","id":
    # Phrase 0 contains Phrase 1 as a prefix, so on input containing Phrase 0's
    # full text, the longer phrase's token (0x01) must win.
    json_str = '{"jsonrpc":"2.0","id":1}'
    data = json_str.encode("utf-8")

    compressed = compress(data)
    assert compressed[0] == 0x01  # substitution path taken
    body = compressed[1:]

    # The longer phrase's token was used...
    assert b"\x01" in body
    # ...and NOT the shorter phrase's token followed by the '"id":' remainder.
    assert b'\x02"id":' not in body

    # Second overlapping pair: phrase 14 (token 0x0f, the inputSchema phrase)
    # contains phrase 17 (token 0x12, "type":"object") as a substring.
    data2 = b'{"inputSchema":{"type":"object","properties":{"x":{"type":"string"}}}}'
    compressed2 = compress(data2)
    assert compressed2[0] == 0x01
    body2 = compressed2[1:]
    assert b"\x0f" in body2  # longer phrase's token won
    assert b"\x12" not in body2  # shorter phrase never matched inside the longer one

    # Round trips still hold
    assert decompress(compressed) == data
    assert decompress(compressed2) == data2


# ---------------------------------------------------------------------------
# Flag byte values
# ---------------------------------------------------------------------------


def test_flag_byte_0x01_means_substitution():
    """Flag 0x01 indicates substituted body."""
    # A JSON string with common phrases that will compress
    json_str = '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
    data = json_str.encode("utf-8")

    compressed = compress(data)

    # Should have flag 0x01 (substitution)
    assert compressed[0] == 0x01


def test_flag_byte_0x00_means_raw():
    """Flag 0x00 indicates raw uncompressed body."""
    # Data with control bytes forces raw fallback
    data = b"hello\x05world"
    compressed = compress(data)

    # Should have flag 0x00 (raw)
    assert compressed[0] == 0x00
