<div align="center">

# 🔊 Susurra

### An authenticated MCP transport that carries real AI tool calls over sound

*No wifi. No bluetooth. No cable. An AI agent on one laptop calls a live tool on another —
and the entire exchange travels through open air as audible chirps.*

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
│                          │   ♪♫♪  request     │                          │
│   Claude decides to      │  ───────────────►  │   verifies signature,    │
│   call a tool            │    through the     │   fetches live data      │
│                          │      speaker       │                          │
│   hears the answer,      │  ◄───────────────  │   chirps the result      │
│   finishes its reply     │   response  ♪♫♪    │   back                   │
└──────────────────────────┘                    └──────────────────────────┘
```

</div>

---

## The 30-second version

**Susurra** is a custom transport layer for the [Model Context Protocol](https://modelcontextprotocol.io) that replaces the usual stdio pipe or HTTP connection with **sound waves** — played from a real speaker, captured by a real microphone.

An AI agent asks *"what's the Bitcoin price right now?"* — a question it cannot answer without live data. Its machine has no network path to anything. So the tool call leaves through the **speaker**, crosses the room as a short melody of tones, gets decoded, **cryptographically verified**, and executed on a second machine that *is* online. The live answer chirps back the same way. The agent completes its reply with a genuinely fresh number, and at no point did a network packet cross between the two machines.

This is **not** "AI agents talking in beeps." It's a spec-compliant MCP transport: structured tool discovery, typed JSON-RPC calls, real results — with authentication, replay protection, and reflection resistance built in. A bone-stock MCP client and a bone-stock MCP server run over it with **zero knowledge that sound is underneath**.

> **What it is:** a deliberate, narrow, audible, tamper-evident channel for the situations where you'd rather not have a network bridge at all. Think air-gapped hardware wallets, which cross the gap with QR codes — this crosses it with sound, needing no camera and no special hardware.
>
> **What it is not:** a general-purpose transport, a bulk data channel, or fast. Bandwidth is ~8–16 bytes/second. It supports one small, occasional, deliberate tool call at a time. That's the point.

---

## See it happen

One full tool call, end to end. Every arrow crossing the middle is *literally sound in the air*:

```mermaid
sequenceDiagram
    participant C as 🤖 Cold machine<br/>(agent, offline)
    participant H as 🌐 Hot machine<br/>(server, online)

    Note over C,H: — everything below travels acoustically —
    C->>H: ♪ initialize (MCP handshake)
    H->>C: ♪ ACK, then capabilities
    C->>H: ♪ tools/list
    H->>C: ♪ btc_price, weather (with schemas)
    Note over C: Claude reads the question,<br/>decides to call btc_price
    C->>H: ♪ tools/call btc_price {currency: "USD"}
    Note over H: HMAC verified ✓ counter fresh ✓<br/>live HTTPS fetch to Coinbase
    H->>C: ♪ "1 BTC = 67890.12 USD"
    Note over C: Claude answers with the live value
```

And what happens when someone in the room plays a *recorded* copy of a legitimate message back at either machine:

```mermaid
sequenceDiagram
    participant A as 📱 Attacker's phone
    participant H as 🌐 Hot machine

    A->>H: ♪ replayed recording of a real, signed tool call
    Note over H: tag verifies... but counter is stale ✗<br/>DROPPED, logged, never executed
    A->>H: ♪ forged tool call (no key)
    Note over H: HMAC tag invalid ✗<br/>DROPPED before parsing
```

*Anyone can shout into this channel. Only signed, fresh, correctly-directed messages get through.*

---

## Quick start

You need two machines (or two terminals on one machine — real speaker, real mic, real air in between).

```bash
# Both machines
git clone https://github.com/<you>/susurra && cd susurra
python -m venv .venv && source .venv/bin/activate
pip install -e .

# Both machines: agree on a secret OUT-OF-BAND (type it, USB stick — never over the air)
export SUSURRA_SECRET="something-you-both-typed-in"
```

**Hot machine** (the one with internet):

```bash
susurra-server            # serves btc_price + weather over sound
susurra-server --approve  # hardware-wallet mode: a human must approve each call
```

**Cold machine** (the one you're keeping off the network):

```bash
# no AI — scripted MCP client, great for testing and timing
susurra-call                                   # list the tools, over sound
susurra-call btc_price --arg currency=EUR      # one real call, result printed
susurra-call btc_price --repeat 10             # measure median round-trip time

# the real thing — Claude decides when to call the tool
export ANTHROPIC_API_KEY=sk-ant-...
susurra-agent "What is the current Bitcoin price in USD?"
```

Then turn your volume up and listen to an MCP session.

<details>
<summary><b>🎚️ Troubleshooting the audio path</b> (read this if nothing decodes)</summary>
<br>

The single most common silent failure: **OS echo cancellation and noise suppression actively remove speaker output from mic input** — exactly the signal you need. Check your OS microphone "enhancements"/processing settings and disable them.

Other things that help:

- **Moderate volume, not max** — clipping distorts the tones ggwave needs to distinguish.
- If the built-in speaker and mic are too close together to decode cleanly, an external speaker a foot away usually fixes it.
- `--protocol` selects the ggwave mode (default `0`, the audible normal mode — most robust, and hearing the exchange is half the fun). Faster modes exist; trade reliability for speed only after the normal mode works in your room.
- `-v` turns on DEBUG logging on every layer — you can watch each chunk, ACK, signature check, and fetch scroll by, which doubles as the live status display.
</details>

---

## How it works

Five small layers, each independently tested, each knowing only the one below it:

```mermaid
flowchart TB
    subgraph COLD ["🧊 cold machine"]
        A1["Agent loop (Claude via Anthropic API)"]
        B1["MCP ClientSession — stock SDK, unmodified"]
        C1["Transport bridge (async ⇄ threads)"]
        D1["Security — HMAC sign/verify, anti-replay"]
        E1["Framing — chunks, ACK/NACK, retransmit"]
        F1["Audio — ggwave FSK ⇄ speaker/mic"]
        A1 --> B1 --> C1 --> D1 --> E1 --> F1
    end
    subgraph HOT ["🔥 hot machine"]
        F2["Audio — ggwave FSK ⇄ speaker/mic"]
        E2["Framing — chunks, ACK/NACK, retransmit"]
        D2["Security — HMAC sign/verify, anti-replay"]
        C2["Transport bridge (async ⇄ threads)"]
        B2["FastMCP server — stock SDK, unmodified"]
        G2["Live tools: btc_price · weather"]
        F2 --> E2 --> D2 --> C2 --> B2 --> G2
    end
    F1 <-. "♪♫  sound through open air  ♫♪" .-> F2
```

The top and bottom of each stack are *someone else's unmodified code* — the official MCP SDK above, ggwave's signal processing below. Everything in between is Susurra. Click into any layer:

<details>
<summary><b>🔈 Audio layer</b> — bytes ⇄ sound <code>(susurra/audio.py)</code></summary>
<br>

Built on [ggwave](https://github.com/ggerganov/ggwave) (MIT, by Georgi Gerganov), which does the hard signal processing: each payload becomes a sequence of multi-frequency FSK tones — think *"every byte becomes a chord"* — with Reed-Solomon error correction baked in. Susurra never touches modulation math.

The interface the rest of the stack sees is deliberately tiny:

- `send(payload)` — encode ≤140 bytes to a float32 waveform, play it through `sounddevice`, block until done
- `start_listening(callback)` — a background thread feeds mic blocks into the decoder; the callback fires with each complete decoded payload
- `is_channel_busy()` — "is someone talking right now?" (used for collision avoidance above)

Two subtleties that matter:

1. **Half-duplex guard.** While transmitting, the listener discards mic input — otherwise a machine would decode *its own speaker output* and confuse itself. Sound is a shared medium; one side talks at a time.
2. **Codec separated from hardware.** Encode/decode are pure functions (bytes in, bytes out), so tests exercise the real ggwave round trip in memory with no soundcard, and the library imports fine on machines with no audio hardware.

**Measured airtime** (this number shapes every layer above): **~60 ms per byte + ~0.8 s fixed overhead** per transmission in Fast mode. A full 140-byte payload is ~9 seconds of sound. Every byte is precious.
</details>

<details>
<summary><b>📦 Framing layer</b> — big messages over a tiny, lossy pipe <code>(susurra/framing.py)</code></summary>
<br>

ggwave moves ≤140 bytes per transmission, and sometimes a transmission is lost (too quiet, noise) or decodes wrong. An MCP message is 100–2000 bytes. So this layer rebuilds TCP-style reliability in miniature — it's the engineering heart of the project.

**Every transmission is one frame with a 7-byte header:**

```
[type:1] [msg_id:2] [seq:1] [total:1] [crc16:2] [body ≤133]
   │         │         │        │         │
   │         │         │        │         └─ corrupted frames silently dropped
   │         │         │        └─ "…of 5 chunks total"
   │         │         └─ "this is chunk 3…"
   │         └─ random per-message ID so stale chunks can't cross-contaminate
   └─ DATA ("a slice"), ACK ("got it all"), or NACK ("resend these: …")
```

**The reliability dance:**

1. Sender splits the message into ≤100-byte chunks, checks the channel is quiet (don't talk over someone), transmits all chunks back-to-back, goes silent, listens.
2. Receiver collects chunks by `msg_id`. All present → deliver upward + send ACK. Gap timeout with pieces missing → send NACK listing *exactly* the missing sequence numbers.
3. Sender retransmits **only the listed chunks** (selective retransmission — resending everything would waste enormous airtime). Three failed rounds → a transport error surfaces upward.

**Edge cases the tests pin down:** a lost ACK (receiver recognizes the completed `msg_id` from a small cache and re-ACKs — the message is never delivered twice); duplicate chunks; a 15%-corruption channel still delivering correctly; a message claiming >20 chunks rejected before wasting memory or airtime; and a flood of forged `msg_id`s can't grow the partial-message table beyond a hard cap (oldest evicted, timers cancelled) — because the CRC is unkeyed, anyone can mint valid-*looking* frames, so the table must be bounded.

Development trick worth stealing: the whole protocol was built against an **in-memory fake audio pair** with seeded random drops and corruption — a full test cycle in milliseconds instead of 30+ acoustic seconds. The fake lives only in `tests/` and is unimportable from production code; everything shipped runs on real air.
</details>

<details>
<summary><b>🔐 Security layer</b> — only signed, fresh messages get through <code>(susurra/security.py)</code></summary>
<br>

Sound is a **broadcast medium**. Anyone in acoustic range can record your traffic and — much worse — *inject their own*: a phone playing crafted tones could feed the agent a forged "tool result" containing a prompt injection, or feed the server a forged tool call. Without this layer, the premise "safer than a network bridge" would be false. It is not optional.

**Every message travels inside a signed envelope:**

```
envelope = counter(4B) ‖ plaintext ‖ tag(8B)
tag      = HMAC-SHA256(key, direction(1B) ‖ msg_id(2B) ‖ counter(4B) ‖ plaintext)[:8]
```

- **The shared key never touches the sound channel.** Both machines derive it (SHA-256) from a passphrase the humans exchange out-of-band — `SUSURRA_SECRET` env var or a `.susurra-secret` file.
- **The tag** is a keyed checksum only key-holders can produce, compared in constant time. One flipped bit anywhere → silently dropped. It's bound to the framing `msg_id` too, so a valid envelope can't be grafted onto different framing.
- **The counter defeats replay.** Each side only accepts counters strictly greater than the last accepted. Re-record and replay a legitimate message → stale counter → dropped. The counter seeds from wall-clock time, so a restarted process naturally continues above its old values with no persisted state.
- **The direction byte defeats reflection** — the sneakiest attack here. Both ends share one key, so without it, a captured client→server frame replayed *back at the client's own microphone* would still verify — and its counter could ratchet the client's replay watermark past every future genuine server reply, permanently deafening the session. The fix: mix a 1-byte direction into the HMAC (never transmitted — both ends already know both roles). Each side signs with its own direction and accepts only the opposite, so a reflected frame fails the tag check *before* the counter is ever touched.
- **Fail closed, in the right order.** Tag first, *then* counter — so a forger can never poison replay state. Every rejection is dropped, logged, and counted; nothing unverified ever reaches the layer above.

The test suite for this layer is **staged attacks over the real stack**: replays from an attacker's own transmitter, reflections, single flipped bytes with the frame CRC recomputed so only the HMAC can catch them, garbage, wrong keys, stale counters, simulated restarts.

**Honest caveat:** HMAC gives integrity and authenticity, **not confidentiality** — an eavesdropper can read (but never forge, replay, or reflect) payloads. Fine for the demo's non-sensitive data; authenticated encryption is the natural stretch goal.
</details>

<details>
<summary><b>🗜️ Wire compression</b> — shaving seconds off every message <code>(susurra/wire.py)</code></summary>
<br>

At ~60 ms of airtime per byte, a 200-byte message costs ~12 seconds of sound — and MCP messages are stuffed with predictable boilerplate. Every single one starts with `"jsonrpc":"2.0"`; every tool call contains `"method":"tools/call","params":{"name":"`. Transmitting those same long strings acoustically over and over is pure waste.

**The trick:** valid JSON text can never contain raw control bytes `0x01–0x1F` (the spec forces them to be escaped, like `\u0001`) — so those byte values are *free real estate*. A fixed table of 22 common MCP boilerplate phrases each maps to a single control byte: `"jsonrpc":"2.0","id":` (21 bytes) becomes `\x01` (1 byte). Decompression is the reverse substitution — unambiguous, no JSON parsing anywhere, pure byte-level replacement that can't choke on anything.

**Safety valve:** output is `flag byte + body`. If the input already contains control bytes (not clean JSON) or substitution wouldn't shrink it, the flag says "raw, untouched." Guarantees, tested across random binary inputs: `decompress(compress(x)) == x` for *any* bytes, and output never exceeds input + 1 byte.

**Measured savings:** a `tools/call` request shrinks 121 → 81 bytes (**33%**); a `tools/list` response 186 → 110 (**41%**). That's 2–5 seconds of airtime saved per message, for one flag byte of overhead. The HMAC signs the compressed form, so framing and audio move fewer chunks.
</details>

<details>
<summary><b>🌉 MCP transport bridge</b> — the transparency proof <code>(susurra/transport.py)</code></summary>
<br>

This is the adapter that lets **unmodified MCP SDK code** run over sound — the proof that Susurra is a real transport, not a demo hack. A stock `mcp.ClientSession` and a stock FastMCP server complete `initialize` → `tools/list` → `tools/call` through the stack with zero knowledge that a speaker is underneath.

The impedance mismatch it solves: the MCP SDK is async (anyio); the acoustic stack is threads-and-blocking (a send can block for *minutes* of retransmission). The bridge exposes the SDK's own transport contract — an async context manager yielding a read stream and a write stream — and pumps them:

- **Inbound:** verified messages arrive on a background audio thread → queue → async pump decompresses, parses JSON-RPC, pushes to the session.
- **Outbound:** the pump drains the session's writes, serializes compactly, compresses, and runs the blocking acoustic send on a worker thread so the event loop stays live while sound plays.

One deliberate divergence from the SDK's stdio reference transport: **garbage never reaches the session.** stdio forwards parse failures into the session as exceptions; on a broadcast medium that would let any noise-maker in the room poison the MCP session. Here, anything that fails decompression or parsing — even if correctly signed — is dropped and logged, and the tests prove an attacker blasting noise mid-session doesn't stop the next legitimate call from succeeding. A genuinely dead link (all retries exhausted) *is* forwarded — that's a real signal the caller must see.
</details>

<details>
<summary><b>🤖 The agent loop & demo tools</b> <code>(susurra/agent.py · susurra/demo_tools.py)</code></summary>
<br>

`susurra-agent` gives Claude the tools it discovered *over sound* and lets Claude decide when to call one — the standard Messages API tool-use loop, with two acoustic twists: the system prompt tells Claude the channel is slow (call a tool at most once, only if needed — token frugality is airtime frugality), and the synchronous Anthropic API call runs on a worker thread so the same event loop can keep pumping the sound transport's ACKs.

The hot side serves exactly **two deliberately boring tools**:

| Tool | Source | Returns (~20 bytes) |
|---|---|---|
| `btc_price(currency)` | Coinbase spot API | `1 BTC = 67890.12 USD` |
| `weather(latitude, longitude)` | open-meteo | `14.2°C, wind 8 km/h` |

Why two? The **generality proof**: adding the second tool required zero changes to transport, framing, or security code — evidence this is a real transport, not a rigged demo. Why boring? Terse results are a feature at 60 ms/byte. The tool set doubles as the **security allowlist** — the server exposes only what's registered, both are read-only fetches, inputs are validated (a currency like `usd/evil` is rejected before any URL is built), and every fetch is logged loudly so observers watch the hot machine really hit the internet the moment the chirps decode.

**`--approve` is the hardware-wallet moment:** each decoded call prints its name and arguments and waits for a human keypress before executing. Deny it and the HTTP fetch provably never happens.
</details>

---

## Threat model at a glance

| Attack from anyone in acoustic range | Defense | Layer |
|---|---|---|
| 🎭 Forge a tool call / poisoned tool result | HMAC tag — no key, no valid tag | Security |
| 🔁 Record a real message, replay it later | Monotonic counter — stale = dropped | Security |
| 🪞 Reflect a machine's own message back at it | Direction byte in the HMAC — wrong direction = dropped | Security |
| ✂️ Tamper with one byte mid-air | CRC catches noise; HMAC catches adversaries | Framing + Security |
| 📢 Flood junk frames with fake IDs | Bounded partial table, payload cap, chunk cap | Framing |
| 🧨 Signed-but-malformed payload poisoning the session | Drop-and-log, never forwarded | Transport |
| 🗣️ Trick the server into a dangerous operation | Read-only allowlist of two tools + optional human approval | Server |
| 👂 Eavesdrop on payloads | **Not defended** — integrity ≠ confidentiality; documented openly | — |

---

## The numbers

Measured on the real codec (in-memory, exact) and the real acoustic path:

| Metric | Value |
|---|---|
| Raw airtime | ~60 ms/byte + ~0.8 s fixed per transmission (ggwave Fast mode) |
| Max payload per transmission | 140 bytes (~9 s of sound) |
| Framing overhead | 7-byte header per chunk |
| Security overhead | 12 bytes per message (4 counter + 8 tag) |
| Compression: `tools/call` request | 121 → 81 bytes (**−33%**) |
| Compression: `tools/list` response | 186 → 110 bytes (**−41%**) |
| Test suite | 118 tests, ~13 s (protocol logic runs over an in-memory harness; the acoustic path is exercised by the real CLIs) |

`susurra-call <tool> --repeat 10` prints per-run round-trip times and the median — measure your own room; results vary with distance, volume, and ambient noise. The MCP `initialize` handshake is timed separately, because *even protocol initialization happens over sound*.

---

## Honest limitations

Susurra is honest about being a narrow channel — that's the design, not an apology:

- **~8–16 bytes/second.** One small tool call takes tens of seconds end to end. The `initialize` + `tools/list` handshake (FastMCP auto-generates ~400-byte schemas per tool) costs dozens of seconds before the first call.
- **Environmentally sensitive.** Loud rooms, echo cancellation, clipping speakers, and distance all degrade decoding. The NACK/retransmit machinery recovers from moderate noise; it can't defeat a rock concert.
- **No confidentiality.** Payloads are authenticated, not encrypted. Anyone in the room can read them. (Authenticated encryption is the top stretch goal.)
- **Half-duplex.** Strict turn-taking; simultaneous transmissions garble each other, by physics.
- **One message at a time.** No pipelining, no concurrency. Deliberate, occasional calls only.

---

<details>
<summary><b>📚 Prior art & what's actually new here</b></summary>
<br>

Standing on shoulders, and saying so:

- **[ggwave](https://github.com/ggerganov/ggwave)** — the data-over-sound codec (FSK modulation, Reed-Solomon) that does all the signal processing. Susurra adds everything above the waveform.
- **[GibberLink](https://github.com/PennyroyalTea/gibberlink)** — the viral "AI agents talk in beeps" demo, built on ggwave. Freeform conversational messages; no framing protocol, no authentication, no MCP.
- **[DataWave](https://github.com/nikita-petko/datawave)** — proved the chunk/ACK/selective-retransmission pattern over ggwave for file transfer. Susurra applies that idea under MCP rather than reinventing it.
- **QR-based air-gapped hardware wallets** — the conceptual ancestor: crossing an air gap with a deliberate, narrow, human-observable channel. Susurra swaps the camera for a microphone.

**What's new:** an *authenticated*, *spec-compliant MCP transport* over acoustic FSK — structured tool discovery and typed tool calls, HMAC integrity, replay and reflection protection, running unmodified MCP SDK code on both ends. To our knowledge nobody had put those pieces together.
</details>

<details>
<summary><b>🧪 Development & testing philosophy</b></summary>
<br>

- **`pip install -e ".[dev]" && pytest`** — 118 tests in ~13 seconds.
- Protocol logic (framing, security, transport, compression) is developed and regression-tested against an **in-memory fake audio pair** with seeded fault injection (drops, corruption) — milliseconds per cycle instead of 30+ acoustic seconds. The fake lives in `tests/` only and cannot be imported by production code; no demo, benchmark, or published number runs on it.
- Security tests are **staged attacks**, not unit checks: real replays, reflections, and tampered bytes driven through the real stack, asserting messages are dropped *and* that protective state was never poisoned.
- The end-to-end test runs a genuine MCP session — stock `ClientSession`, stock FastMCP server, initialize/list/call — over the full stack. "MCP works over this transport" is a regression-tested fact, not a demo anecdote.
- No mocked data, no hardcoded responses, no code path that special-cases the demo scenario exists anywhere in the shipped package.
</details>

---

<div align="center">

**Susurra** — from Latin *susurrare*, "to whisper."

MIT © 2026 Dimural Murat

*Turn your volume up.* 🔊

</div>
