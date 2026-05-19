"""Shared fixtures and configuration for OffLink tests."""

import asyncio
import pytest


@pytest.fixture(scope="session")
def event_loop():
    """Create a session-scoped event loop.

    Prevents "attached to a different loop" warnings when running
    multiple async tests that share resources (e.g. transport servers).
    """
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    yield loop
    loop.close()


@pytest.fixture
def sine_wave_640() -> bytes:
    """440 Hz sine wave, 20 ms = 640 bytes of 16-bit PCM at 16 kHz.

    Useful for codec and mixer tests that need realistic audio data.
    """
    import math
    import struct

    samples = bytearray(640)
    for i in range(320):
        value = int(math.sin(2 * math.pi * 440 * i / 16000) * 8192)
        struct.pack_into("<h", samples, i * 2, value)
    return bytes(samples)


@pytest.fixture
def sine_wave_320() -> bytes:
    """440 Hz sine wave, 10 ms = 320 bytes."""
    import math
    import struct

    samples = bytearray(320)
    for i in range(160):
        value = int(math.sin(2 * math.pi * 440 * i / 16000) * 8192)
        struct.pack_into("<h", samples, i * 2, value)
    return bytes(samples)


@pytest.fixture
def sine_wave_1280() -> bytes:
    """440 Hz sine wave, 40 ms = 1280 bytes."""
    import math
    import struct

    samples = bytearray(1280)
    for i in range(640):
        value = int(math.sin(2 * math.pi * 440 * i / 16000) * 8192)
        struct.pack_into("<h", samples, i * 2, value)
    return bytes(samples)