# OffLink — P2P Voice Intercom for Termux

Multi-peer voice intercom for up to 6 Android phones running in Termux.
No root. No internet. Pure P2P over WiFi hotspot.

## What is OffLink?

OffLink turns a group of Android phones into a real-time push-to-talk (PTT) intercom system using the phone's existing WiFi hotspot. One phone acts as the hotspot hub, the rest connect as clients. Audio is captured via PulseAudio (`parec`), compressed with Opus at 32 kbps, and sent over plain TCP in a star topology. No internet connection, no server, no cloud — just the phones and a power bank.

**Use cases:**
- Motorcycle group rides (budget alternative to Cardo/Sena)
- Skiing/snowboarding groups
- Hiking/outdoor teams without cellular coverage
- Warehouse/event crew communication

## Requirements

- **Android 10+** (tested on Android 12–14)
- **Termux** from [F-Droid](https://f-droid.org/packages/com.termux/) (NOT Google Play — it's outdated)
- **Termux:API** APK from F-Droid
- **Microphone permission** granted to Termux
- **Power bank** for the hotspot phone (recommended — ~2–4 hours battery)
- **Earbuds/headset** strongly recommended (echo cancellation not yet implemented)

## Quick Start

```bash
# One-command install (coming soon)
curl -sSL https://offlink.io/install.sh | bash

# Or locally from the repository:
bash setup/install.sh
```

## Usage

```bash
# Launch OffLink with a rider name
python3 main.py --name rider1

# Enable the browser dashboard
python3 main.py --name rider1 --web

# Force client mode (don't try to become hotspot)
python3 main.py --name rider2 --role CLIENT

# See all options
python3 main.py --help
```

### TUI Controls

| Key | Action |
|-----|--------|
| `q` | Quit OffLink |
| `c` | Toggle chat mode |
| `h` | Show help overlay |

## Architecture

OffLink follows an **MVC pattern** built entirely on `asyncio`:

```
┌─────────────────────────────────────────────┐
│                 Controllers                  │
│  AppController  CallController  ChatController│
├─────────────────────────────────────────────┤
│                  Services                    │
│  AudioPA  VoiceCodec  Transport  Mixer       │
│  Discovery  ChatService  RoomService         │
├─────────────────────────────────────────────┤
│                  Models                      │
│  Peer  Room  Message  Enums                  │
├─────────────────────────────────────────────┤
│                  UI Layer                    │
│  TUI (ANSI)  Browser Dashboard (WebSocket)   │
└─────────────────────────────────────────────┘
```

### Services (detailed)

| Service | File | Purpose |
|---------|------|---------|
| `VoiceCodec` | `services/codec.py` | Opus encode/decode of 16 kHz mono PCM at configurable bitrate and frame duration |
| `AudioMixer` | `services/mixer.py` | Sum PCM frames from up to 6 peers into single output with clamping |
| `TransportService` | `services/transport.py` | Async TCP multi-peer transport with dual streams (voice + chat), keepalive, callbacks |
| `PulseCapture` | `services/audio_pa.py` | Async wrapper around `parec` subprocess for microphone capture |
| `PulsePlayback` | `services/audio_pa.py` | Async wrapper around `paplay` subprocess for speaker playback |
| `DNSDiscovery` | `services/discovery.py` | mDNS peer discovery using python-zeroconf (`_offlink._tcp.local.`) |
| `CallService` | `services/call_service.py` | Call orchestrator with state machine and three concurrent audio pipelines |
| `ChatService` | `services/chat.py` | Chat message send/receive/history with offline queuing |
| `RoomService` | `services/room_service.py` | Room create/join/leave orchestrating transport + discovery |
| `Watchdog` | `services/watchdog.py` | PulseAudio health monitoring with auto-restart and backoff |

## Audio Pipeline

```
Mic → parec → 640B PCM → Opus encode → TCP → Opus decode → Jitter buffer
         ↓                                                      ↓
   16 kHz, 16-bit, mono                                    Per-peer buffer
         ↓                                                      ↓
   20 ms frames                                              MAX_DEPTH=3
         ↓                                                      ↓
    32 kbps Opus                                            100ms max age
         ↓                                                      ↓
    └────────────────────── Mixer ──────────────────────────────┘
                                    ↓
                                paplay → Speaker
```

The three pipelines run concurrently as `asyncio.Task`s:
1. **Capture**: Read mic → Opus encode → TCP broadcast (20 ms loop)
2. **Receive**: TCP callback → Opus decode → Jitter buffer insert
3. **Playback**: Jitter buffer pop per peer → Mix → paplay (20 ms loop)

## Protocol

Binary framing over TCP:

```
Bytes 0–3:  Total payload length (uint32, big-endian) = 1 + len(payload)
Byte 4:     Frame type (uint8)
              0 = VOICE (raw Opus data)
              1 = CHAT (JSON bytes)
              2 = PING
              3 = PONG
              4 = ACK
Bytes 5+:   Payload bytes
```

Maximum frame size: 65 535 bytes. Each peer maintains two TCP streams (one for voice, one for chat) connected via an initial ACK handshake carrying a UUID peer identifier.

## Configuration

Edit `~/.offlink/config.yaml` or use CLI flags:

```yaml
name: rider1
role: auto          # auto | HOTSPOT | CLIENT
voice_port: 8888
chat_port: 8889
web: false
mute: false
```

CLI flags override config file values. The config file is created automatically on first run.

## Development

```bash
# Clone the repository
git clone https://github.com/BerlinXX/offlink
cd offlink

# Create and activate a virtual environment
python3 -m venv venv
source venv/bin/activate

# Install in editable mode
pip install -e .

# Run tests
pytest -v tests/

# Run a specific test file
pytest -v tests/test_codec.py

# Run with coverage
pip install pytest-cov
pytest --cov=offlink tests/
```

### Project structure

```
offlink/
├── offlink/
│   ├── __init__.py
│   ├── config.py          # Configuration dataclass (YAML + CLI merge)
│   ├── main.py            # Entry point with argparse
│   ├── models/
│   │   ├── enums.py       # PeerRole, ConnState, MsgType, CallState
│   │   ├── message.py     # Message dataclass
│   │   ├── peer.py        # Peer dataclass
│   │   └── room.py        # Room dataclass
│   ├── services/
│   │   ├── audio_pa.py    # PulseCapture, PulsePlayback, WakeLock
│   │   ├── call_service.py# Call orchestrator + JitterBuffer
│   │   ├── chat.py        # Chat message service
│   │   ├── codec.py       # VoiceCodec (Opus encode/decode)
│   │   ├── discovery.py   # DNSDiscovery (mDNS)
│   │   ├── mixer.py       # AudioMixer
│   │   ├── protocol.py    # Binary frame encode/decode
│   │   ├── room_service.py# Room management
│   │   ├── transport.py   # TCP multi-peer transport
│   │   └── watchdog.py    # PulseAudio health monitor
│   ├── controllers/       # App, Call, Chat, Room controllers
│   ├── ui/                # TUI and browser dashboard
│   └── tests/             # pytest suite (asyncio_mode = auto)
├── setup/
│   ├── install.sh         # Full install script
│   ├── env_check.py       # Pre-flight environment checks
│   └── configure_pa.sh    # PulseAudio setup for Termux
├── pyproject.toml
└── README.md
```

## Test Suite

| File | Coverage | What it tests |
|------|----------|---------------|
| `tests/test_codec.py` | `VoiceCodec` | Opus roundtrip, bitrate, frame sizes, error handling |
| `tests/test_protocol.py` | `protocol.py` | encode/decode, max size, async I/O, protocol errors |
| `tests/test_mixer.py` | `AudioMixer` | 0/1/3/5 peers, silence, clamping, edge cases |
| `tests/test_transport.py` | `TransportService` | Server+client, broadcast, disconnect, reconnect |
| `tests/test_call_service.py` | `CallService` | Lifecycle, mute, double-hangup, auto-answer, interceptors |
| `tests/test_discovery.py` | `DNSDiscovery` | IP detection, timeout, role detection, cleanup |
| `tests/conftest.py` | (fixtures) | Shared sine wave generators, event loop config |

Run the full suite: `pytest -v tests/`

## Dependencies

| Package | Version | Purpose |
|---------|---------|---------|
| `opuslib-next` | ≥1.1.6 | Opus audio codec bindings |
| `pyyaml` | ≥6.0 | Configuration file parsing |
| `zeroconf` | ≥0.130 | mDNS service discovery |
| `aiohttp` | ≥3.9 | Browser dashboard HTTP server |
| `pytest` | ≥7.0 | Test framework |
| `pytest-asyncio` | (bundled) | Async test support |

## Known Issues

- **Echo**: No acoustic echo cancellation (AEC) in v1. All riders must use earbuds/headset to avoid feedback, especially on motorcycles with wind noise.
- **AP Isolation**: Xiaomi/Redmi phones block client-to-client TCP traffic on their hotspot. The star topology (all traffic through hotspot hub) works around this, but adds ~1 hop of latency.
- **Battery**: Hotspot phone lasts ~2–4 hours depending on model and battery health. A power bank is strongly recommended for group rides.
- **CPU Sleep**: `termux-wake-lock` prevents the phone from sleeping during calls. WakeLock support is built in.
- **Mic in proot**: Development environments running in proot cannot access the real microphone. Use `auto_null` virtual sink for testing.
- **mDNS on some networks**: Some Android hotspot implementations block mDNS multicast. Use `--host <IP>` for manual connection as fallback.

## License

MIT