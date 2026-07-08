<div align="center">

# Susurra

### An authenticated MCP transport that carries real tool calls over sound

No wifi, no bluetooth, no cable. An AI agent on one laptop calls a live tool on
another, and the whole exchange travels through open air as audible chirps.

<br>

![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![MCP](https://img.shields.io/badge/MCP-spec--compliant-8A2BE2)
![Tests](https://img.shields.io/badge/tests-118%20passing-brightgreen)
![License](https://img.shields.io/badge/license-MIT-green)
![Bandwidth](https://img.shields.io/badge/bandwidth-~16%20bytes%2Fsec-orange)

<br>

```
┌──────────────────────────┐                    ┌──────────────────────────┐
│   COLD MACHINE (offline) │                    │    HOT MACHINE (online)  │
│                          │       request      │                          │
│   Claude decides to      │  ───────────────►  │   verifies signature,    │
│   call a tool            │    through the     │   fetches live data      │
│                          │      speaker       │                          │
│   hears the answer,      │  ◄───────────────  │   chirps the result      │
│   finishes its reply     │      response      │   back                   │
└──────────────────────────┘                    └──────────────────────────┘
```

</div>

---

## What it is

Susurra is a custom transport layer for the [Model Context Protocol](https://modelcontextprotocol.io)
that replaces the usual stdio pipe or HTTP connection with sound waves, played
from a real speaker and captured by a real microphone.

An AI agent asks "what's the Bitcoin price right now?", a question it cannot
answer without live data. Its machine has no network path to anything. So the
tool call leaves through the speaker, crosses the room as a short melody of
tones, gets decoded, cryptographically verified, and executed on a second
machine that is online. The live answer chirps back the same way. The agent
completes its reply with a genuinely fresh number, and at no point did a
network packet cross between the two machines.

This is not "AI agents talking in beeps." It is a spec-compliant MCP transport:
structured tool discovery, typed JSON-RPC calls, real results, with
authentication, replay protection, and reflection resistance built in. A stock
MCP client and a stock MCP server run over it without knowing that sound is
underneath.

The intended niche is a deliberate, narrow, audible, tamper-evident channel for
situations where you'd rather not have a network bridge at all. Air-gapped
hardware wallets cross the gap with QR codes; this crosses it with sound,
needing no camera and no special hardware.

What it is not: a general-purpose transport, a bulk data channel, or fast.
Bandwidth is roughly 8 to 16 bytes per second. It supports one small,
occasional, deliberate tool call at a time. That is the point.

---

## See it happen

One full tool call, end to end. Every arrow crossing the middle is sound in the
air:

```mermaid
sequenceDiagram
    participant C as Cold machine<br/>(agent, offline)
    participant H as Hot machine<br/>(server, online)

    Note over C,H: everything below travels acoustically
    C->>H: initialize (MCP handshake)
    H->>C: ACK, then capabilities
    C->>H: tools/list
    H->>C: btc_price, weather (with schemas)
    Note over C: Claude reads the question,<br/>decides to call btc_price
    C->>H: tools/call btc_price {currency: "USD"}
    Note over H: HMAC verified, counter fresh,<br/>live HTTPS fetch to Coinbase
    H->>C: "1 BTC = 67890.12 USD"
    Note over C: Claude answers with the live value
```

And what happens when someone in the room plays a recorded copy of a legitimate
message back at either machine:

```mermaid
sequenceDiagram
    participant A as Attacker's phone
    participant H as Hot machine

    A->>H: replayed recording of a real, signed tool call
    Note over H: tag verifies, but counter is stale.<br/>Dropped, logged, never executed
    A->>H: forged tool call (no key)
    Note over H: HMAC tag invalid.<br/>Dropped before parsing
```

Anyone can shout into this channel. Only signed, fresh, correctly-directed
messages get through.

---

## Quick start

You need two machines, or two terminals on one machine. Either way it's a real
speaker, a real mic, and real air in between.

```bash
# Both machines
git clone https://github.com/<you>/susurra && cd susurra
python -m venv .venv && source .venv/bin/activate
pip install -e .

# Both machines: agree on a secret OUT-OF-BAND (type it, USB stick, never over the air)
export SUSURRA_SECRET="something-you-both-typed-in"
```

Hot machine (the one with internet):

```bash
susurra-server            # serves btc_price + weather over sound
susurra-server --approve  # hardware-wallet mode: a human must approve each call
```

Cold machine (the one you're keeping off the network):

```bash
# no AI: a scripted MCP client, useful for testing and timing
susurra-call                                   # list the tools, over sound
susurra-call btc_price --arg currency=EUR      # one real call, result printed
susurra-call btc_price --repeat 10             # measure median round-trip time

# the real thing: Claude decides when to call the tool
export ANTHROPIC_API_KEY=sk-ant-...
susurra-agent "What is the current Bitcoin price in USD?"
```

Then turn your volume up and listen to an MCP session.

<details>
<summary><b>Troubleshooting the audio path</b> (read this if nothing decodes)</summary>
<br>

The single most common silent failure: OS echo cancellation and noise
suppression actively remove speaker output from mic input, which is exactly the
signal you need. Check your OS microphone "enhancements" or processing settings
and disable them.

Other things that help:

- Moderate volume, not max. Clipping distorts the tones ggwave needs to
  distinguish.
- If the built-in speaker and mic are too close together to decode cleanly, an
  external speaker a foot away usually fixes it.
- `--protocol` selects the ggwave mode (default `0`, the audible normal mode,
  which is the most robust, and hearing the exchange is half the fun). Faster
  modes exist; trade reliability for speed only after the normal mode works in
  your room.
- `-v` turns on DEBUG logging on every layer. You can watch each chunk, ACK,
  signature check, and fetch scroll by, which doubles as a live status display.
</details>

---

## How it works

Five small layers, each independently tested, each knowing only the one below
it:

```mermaid
flowchart TB
    subgraph COLD ["cold machine"]
        A1["Agent loop (Claude via Anthropic API)"]
        B1["MCP ClientSession (stock SDK, unmodified)"]
        C1["Transport bridge (async / threads)"]
        D1["Security (HMAC sign/verify, anti-replay)"]
        E1["Framing (chunks, ACK/NACK, retransmit)"]
        F1["Audio (ggwave FSK, speaker/mic)"]
        A1 --> B1 --> C1 --> D1 --> E1 --> F1
    end
    subgraph HOT ["hot machine"]
        F2["Audio (ggwave FSK, speaker/mic)"]
        E2["Framing (chunks, ACK/NACK, retransmit)"]
        D2["Security (HMAC sign/verify, anti-replay)"]
        C2["Transport bridge (async / threads)"]
        B2["FastMCP server (stock SDK, unmodified)"]
        G2["Live tools: btc_price, weather"]
        F2 --> E2 --> D2 --> C2 --> B2 --> G2
    end
    F1 <-. "sound through open air" .-> F2
```

The top and bottom of each stack are someone else's unmodified code: the
official MCP SDK above, ggwave's signal processing below. Everything in between
is Susurra.

<details>
<summary><b>Audio layer</b>: bytes to sound and back <code>(susurra/audio.py)</code></summary>
<br>

Built on [ggwave](https://github.com/ggerganov/ggwave) (MIT, by Georgi
Gerganov), which does the hard signal processing: each payload becomes a
sequence of multi-frequency FSK tones (every byte becomes a chord, roughly)
with Reed-Solomon error correction baked in. Susurra never touches modulation
math.

The interface the rest of the stack sees is deliberately tiny:

- `send(payload)`: encode up to 140 bytes to a float32 waveform, play it
  through `sounddevice`, block until done
- `start_listening(callback)`: a background thread feeds mic blocks into the
  decoder; the callback fires with each complete decoded payload
- `is_channel_busy()`: is someone talking right now? Used for collision
  avoidance above.

Two subtleties that matter:

1. Half-duplex guard. While transmitting, the listener discards mic input;
   otherwise a machine would decode its own speaker output and confuse itself.
   Sound is a shared medium, so one side talks at a time.
2. Codec separated from hardware. Encode and decode are pure functions (bytes
   in, bytes out), so tests exercise the real ggwave round trip in memory with
   no soundcard, and the library imports fine on machines with no audio
   hardware.

Measured airtime, which shapes every layer above: about 60 ms per byte plus
about 0.8 s fixed overhead per transmission in Fast mode. A full 140-byte
payload is roughly 9 seconds of sound. Every byte is precious.
</details>

<details>
<summary><b>Framing layer</b>: big messages over a tiny, lossy pipe <code>(susurra/framing.py)</code></summary>
<br>

ggwave moves at most 140 bytes per transmission, and sometimes a transmission
is lost (too quiet, noise) or decodes wrong. An MCP message is 100 to 2000
bytes. So this layer rebuilds TCP-style reliability in miniature.

Every transmission is one frame with a 7-byte header:

```
[type:1] [msg_id:2] [seq:1] [total:1] [crc16:2] [body ≤133]
   │         │         │        │         │
   │         │         │        │         └─ corrupted frames silently dropped
   │         │         │        └─ "...of 5 chunks total"
   │         │         └─ "this is chunk 3..."
   │         └─ random per-message ID so stale chunks can't cross-contaminate
   └─ DATA ("a slice"), ACK ("got it all"), or NACK ("resend these: ...")
```

The reliability protocol:

1. The sender splits the message into chunks of up to 100 bytes, checks the
   channel is quiet (don't talk over someone), transmits all chunks
   back-to-back, goes silent, and listens.
2. The receiver collects chunks by `msg_id`. Once all are present it delivers
   the message upward and sends an ACK. If the gap timeout fires with pieces
   missing, it sends a NACK listing exactly the missing sequence numbers.
3. The sender retransmits only the listed chunks; resending everything would
   waste enormous airtime. After three failed rounds, a transport error
   surfaces upward.

Edge cases the tests pin down: a lost ACK (the receiver recognizes the
completed `msg_id` from a small cache and re-ACKs, so the message is never
delivered twice); duplicate chunks; a channel corrupting 15% of frames still
delivering correctly; a message claiming more than 20 chunks rejected before
wasting memory or airtime; and a flood of forged `msg_id`s that cannot grow the
partial-message table beyond a hard cap (oldest evicted, timers cancelled).
That last one matters because the CRC is unkeyed, so anyone can mint
valid-looking frames and the table must be bounded.

A development trick that paid off: the whole protocol was built against an
in-memory fake audio pair with seeded random drops and corruption, giving a
full test cycle in milliseconds instead of 30-plus acoustic seconds. The fake
lives only in `tests/` and cannot be imported from production code; everything
shipped runs on real air.
</details>

<details>
<summary><b>Security layer</b>: only signed, fresh messages get through <code>(susurra/security.py)</code></summary>
<br>

Sound is a broadcast medium. Anyone in acoustic range can record your traffic
and, much worse, inject their own: a phone playing crafted tones could feed the
agent a forged "tool result" containing a prompt injection, or feed the server
a forged tool call. Without this layer, the premise "safer than a network
bridge" would be false. It is not optional.

Every message travels inside a signed envelope:

```
envelope = counter(4B) ‖ plaintext ‖ tag(8B)
tag      = HMAC-SHA256(key, direction(1B) ‖ msg_id(2B) ‖ counter(4B) ‖ plaintext)[:8]
```

- The shared key never touches the sound channel. Both machines derive it
  (SHA-256) from a passphrase the humans exchange out-of-band, via the
  `SUSURRA_SECRET` env var or a `.susurra-secret` file.
- The tag is a keyed checksum only key-holders can produce, compared in
  constant time. One flipped bit anywhere and the message is silently dropped.
  It is bound to the framing `msg_id` too, so a valid envelope can't be grafted
  onto different framing.
- The counter defeats replay. Each side only accepts counters strictly greater
  than the last accepted. Re-record and replay a legitimate message and the
  stale counter gets it dropped. The counter seeds from wall-clock time, so a
  restarted process naturally continues above its old values with no persisted
  state.
- The direction byte defeats reflection, the sneakiest attack here. Both ends
  share one key, so without it, a captured client-to-server frame replayed back
  at the client's own microphone would still verify, and its counter could
  ratchet the client's replay watermark past every future genuine server reply,
  permanently deafening the session. The fix is to mix a 1-byte direction into
  the HMAC (never transmitted; both ends already know both roles). Each side
  signs with its own direction and accepts only the opposite, so a reflected
  frame fails the tag check before the counter is ever touched.
- Fail closed, in the right order. Tag first, then counter, so a forger can
  never poison replay state. Every rejection is dropped, logged, and counted;
  nothing unverified ever reaches the layer above.

The test suite for this layer is staged attacks over the real stack: replays
from an attacker's own transmitter, reflections, single flipped bytes with the
frame CRC recomputed so only the HMAC can catch them, garbage, wrong keys,
stale counters, simulated restarts.

One caveat worth stating plainly: HMAC gives integrity and authenticity, not
confidentiality. An eavesdropper can read (but never forge, replay, or reflect)
payloads. That is fine for the demo's non-sensitive data; authenticated
encryption is the natural next step.
</details>

<details>
<summary><b>Wire compression</b>: shaving seconds off every message <code>(susurra/wire.py)</code></summary>
<br>

At about 60 ms of airtime per byte, a 200-byte message costs about 12 seconds
of sound, and MCP messages are stuffed with predictable boilerplate. Every
single one starts with `"jsonrpc":"2.0"`; every tool call contains
`"method":"tools/call","params":{"name":"`. Transmitting those same long
strings acoustically over and over is pure waste.

The trick: valid JSON text can never contain raw control bytes `0x01-0x1F`
(the spec forces them to be escaped, like `\u0001`), so those byte values are
available. A fixed table of 22 common MCP boilerplate phrases each maps to a
single control byte: `"jsonrpc":"2.0","id":` (21 bytes) becomes `\x01` (1
byte). Decompression is the reverse substitution: unambiguous, no JSON parsing
anywhere, pure byte-level replacement that can't choke on anything.

There is a safety valve. Output is a flag byte plus the body. If the input
already contains control bytes (not clean JSON) or substitution wouldn't
shrink it, the flag says "raw, untouched." Two guarantees, tested across
random binary inputs: `decompress(compress(x)) == x` for any bytes, and output
never exceeds input plus one byte.

Measured savings: a `tools/call` request shrinks from 121 to 81 bytes (33%); a
`tools/list` response from 186 to 110 (41%). That is 2 to 5 seconds of airtime
saved per message, for one flag byte of overhead. The HMAC signs the
compressed form, so framing and audio move fewer chunks.
</details>

<details>
<summary><b>MCP transport bridge</b>: the transparency proof <code>(susurra/transport.py)</code></summary>
<br>

This is the adapter that lets unmodified MCP SDK code run over sound, and the
proof that Susurra is a real transport rather than a demo hack. A stock
`mcp.ClientSession` and a stock FastMCP server complete initialize, tools/list,
and tools/call through the stack without knowing a speaker is underneath.

The impedance mismatch it solves: the MCP SDK is async (anyio); the acoustic
stack is threads-and-blocking (a send can block for minutes of retransmission).
The bridge exposes the SDK's own transport contract, an async context manager
yielding a read stream and a write stream, and pumps them:

- Inbound: verified messages arrive on a background audio thread, go into a
  queue, and an async pump decompresses, parses JSON-RPC, and pushes to the
  session.
- Outbound: the pump drains the session's writes, serializes compactly,
  compresses, and runs the blocking acoustic send on a worker thread so the
  event loop stays live while sound plays.

One deliberate divergence from the SDK's stdio reference transport: garbage
never reaches the session. stdio forwards parse failures into the session as
exceptions; on a broadcast medium that would let any noise-maker in the room
poison the MCP session. Here, anything that fails decompression or parsing,
even if correctly signed, is dropped and logged, and the tests prove an
attacker blasting noise mid-session doesn't stop the next legitimate call from
succeeding. A genuinely dead link (all retries exhausted) is forwarded, because
that is a real signal the caller must see.
</details>

<details>
<summary><b>The agent loop and demo tools</b> <code>(susurra/agent.py, susurra/demo_tools.py)</code></summary>
<br>

`susurra-agent` gives Claude the tools it discovered over sound and lets Claude
decide when to call one. It is the standard Messages API tool-use loop, with
two acoustic twists: the system prompt tells Claude the channel is slow (call a
tool at most once, only if needed, since token frugality is airtime frugality),
and the synchronous Anthropic API call runs on a worker thread so the same
event loop can keep pumping the sound transport's ACKs.

The hot side serves exactly two deliberately boring tools:

| Tool | Source | Returns (~20 bytes) |
|---|---|---|
| `btc_price(currency)` | Coinbase spot API | `1 BTC = 67890.12 USD` |
| `weather(latitude, longitude)` | open-meteo | `14.2°C, wind 8 km/h` |

Why two? Adding the second tool required zero changes to transport, framing,
or security code, which is evidence this is a real transport rather than a
rigged demo. Why boring? Terse results are a feature at 60 ms per byte. The
tool set doubles as the security allowlist: the server exposes only what is
registered, both are read-only fetches, inputs are validated (a currency like
`usd/evil` is rejected before any URL is built), and every fetch is logged
loudly so observers can watch the hot machine really hit the internet the
moment the chirps decode.

`--approve` puts a human in the loop, hardware-wallet style: each decoded call
prints its name and arguments and waits for a keypress before executing. Deny
it and the HTTP fetch provably never happens.
</details>

---

## Threat model at a glance

| Attack from anyone in acoustic range | Defense | Layer |
|---|---|---|
| Forge a tool call or poisoned tool result | HMAC tag; no key, no valid tag | Security |
| Record a real message, replay it later | Monotonic counter; stale means dropped | Security |
| Reflect a machine's own message back at it | Direction byte in the HMAC; wrong direction means dropped | Security |
| Tamper with one byte mid-air | CRC catches noise; HMAC catches adversaries | Framing + Security |
| Flood junk frames with fake IDs | Bounded partial table, payload cap, chunk cap | Framing |
| Signed-but-malformed payload poisoning the session | Drop and log, never forwarded | Transport |
| Trick the server into a dangerous operation | Read-only allowlist of two tools, plus optional human approval | Server |
| Eavesdrop on payloads | Not defended; integrity is not confidentiality (documented openly) | |

---

## The numbers

Measured on the real codec (in-memory, exact) and the real acoustic path:

| Metric | Value |
|---|---|
| Raw airtime | ~60 ms/byte + ~0.8 s fixed per transmission (ggwave Fast mode) |
| Max payload per transmission | 140 bytes (~9 s of sound) |
| Framing overhead | 7-byte header per chunk |
| Security overhead | 12 bytes per message (4 counter + 8 tag) |
| Compression: `tools/call` request | 121 → 81 bytes (33% smaller) |
| Compression: `tools/list` response | 186 → 110 bytes (41% smaller) |
| Test suite | 118 tests, ~13 s (protocol logic runs over an in-memory harness; the acoustic path is exercised by the real CLIs) |

`susurra-call <tool> --repeat 10` prints per-run round-trip times and the
median. Measure your own room; results vary with distance, volume, and ambient
noise. The MCP `initialize` handshake is timed separately, because even
protocol initialization happens over sound.

---

## Limitations

Susurra is a narrow channel by design, not by accident:

- Roughly 8 to 16 bytes per second. One small tool call takes tens of seconds
  end to end. The `initialize` plus `tools/list` handshake (FastMCP
  auto-generates ~400-byte schemas per tool) costs dozens of seconds before the
  first call.
- Environmentally sensitive. Loud rooms, echo cancellation, clipping speakers,
  and distance all degrade decoding. The NACK/retransmit machinery recovers
  from moderate noise; it can't defeat a rock concert.
- No confidentiality. Payloads are authenticated, not encrypted. Anyone in the
  room can read them. Authenticated encryption is the top item on the roadmap.
- Half-duplex. Strict turn-taking; simultaneous transmissions garble each
  other, by physics.
- One message at a time. No pipelining, no concurrency. Deliberate, occasional
  calls only.

---

<details>
<summary><b>Prior art and what's new here</b></summary>
<br>

Standing on shoulders, and saying so:

- [ggwave](https://github.com/ggerganov/ggwave): the data-over-sound codec
  (FSK modulation, Reed-Solomon) that does all the signal processing. Susurra
  adds everything above the waveform.
- [GibberLink](https://github.com/PennyroyalTea/gibberlink): the viral "AI
  agents talk in beeps" demo, built on ggwave. Freeform conversational
  messages; no framing protocol, no authentication, no MCP.
- [DataWave](https://github.com/nikita-petko/datawave): proved the
  chunk/ACK/selective-retransmission pattern over ggwave for file transfer.
  Susurra applies that idea under MCP rather than reinventing it.
- QR-based air-gapped hardware wallets: the conceptual ancestor, crossing an
  air gap with a deliberate, narrow, human-observable channel. Susurra swaps
  the camera for a microphone.

What's new: an authenticated, spec-compliant MCP transport over acoustic FSK.
Structured tool discovery and typed tool calls, HMAC integrity, replay and
reflection protection, running unmodified MCP SDK code on both ends. To our
knowledge nobody had put those pieces together.
</details>

<details>
<summary><b>Development and testing</b></summary>
<br>

- `pip install -e ".[dev]" && pytest` runs 118 tests in about 13 seconds.
- Protocol logic (framing, security, transport, compression) is developed and
  regression-tested against an in-memory fake audio pair with seeded fault
  injection (drops, corruption), taking milliseconds per cycle instead of
  30-plus acoustic seconds. The fake lives in `tests/` only and cannot be
  imported by production code; no demo, benchmark, or published number runs on
  it.
- Security tests are staged attacks, not unit checks: real replays,
  reflections, and tampered bytes driven through the real stack, asserting
  messages are dropped and that protective state was never poisoned.
- The end-to-end test runs a genuine MCP session (stock `ClientSession`, stock
  FastMCP server, initialize/list/call) over the full stack. "MCP works over
  this transport" is a regression-tested fact, not a demo anecdote.
- No mocked data, no hardcoded responses, and no code path that special-cases
  the demo scenario exists anywhere in the shipped package.
</details>

---

<div align="center">

**Susurra**, from Latin *susurrare*, "to whisper."

MIT © 2026 Dimural Murat

*Turn your volume up.*

</div>
