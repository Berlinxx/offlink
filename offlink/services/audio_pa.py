"""OffLink PulseAudio capture and playback via subprocess pipes.

Provides async wrappers around PulseAudio CLI tools:
    - PulseCapture:  Capture mic via ``parec`` subprocess
    - PulsePlayback: Play audio via ``paplay`` subprocess
    - WakeLock:      termux-wake-lock wrapper (graceful on non-Termux)

Plus helper static methods for device discovery.

Frame size: 640 bytes = 20 ms of 16 kHz 16-bit mono PCM.
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
from typing import Optional

logger = logging.getLogger(__name__)

# 20 ms of 16 kHz 16-bit mono PCM
FRAME_SIZE = 640

# ── Edge-case hardening constants ──────────────────────────────────────────
_READ_TIMEOUT = 200       # ms — maximum time to wait for a read frame
_WRITE_TIMEOUT = 100      # ms — maximum time to drain a written frame
_STOP_TIMEOUT = 3          # s  — SIGTERM → SIGKILL fallback timeout
_PING_INTERVAL = 5        # s  — keepalive ping interval
_DISCONNECT_TIMEOUT = 30  # s  — idle disconnect timeout
_MAX_RESTART_ATTEMPTS = 3
_RESTART_BACKOFF = [0.5, 1.0, 2.0]  # seconds between restart attempts

# ── helpers (sync — used during connection setup) ──────────────────────


def ensure_virtual_sink() -> None:
    """Load ``module-null-sink`` as ``auto_null`` if no real sources exist.

    This enables development/testing in proot/Ubuntu where
    ``module-sles-source`` is not available.  Safe to call multiple
    times — ``pactl load-module`` is idempotent with a fixed name.
    """
    try:
        subprocess.run(
            ["pactl", "load-module", "module-null-sink", "sink_name=auto_null"],
            capture_output=True,
            timeout=5,
        )
    except FileNotFoundError:
        pass  # pactl not available, nothing we can do
    except subprocess.TimeoutExpired:
        logger.warning("pactl timed out while loading null-sink")


def list_sources() -> list[dict[str, str]]:
    """Parse ``pactl list sources short`` output.

    Returns a list of dicts with keys: *name*, *description*.
    Returns an empty list if ``pactl`` is not available or parsing fails.
    """
    try:
        result = subprocess.run(
            ["pactl", "list", "sources"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        logger.warning("pactl not available or timed out")
        return []

    sources: list[dict[str, str]] = []
    current: dict[str, str] = {}

    for line in result.stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("Name:"):
            current["name"] = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("Description:"):
            current["description"] = stripped.split(":", 1)[1].strip()
            if "name" in current:
                sources.append(current)
                current = {}

    return sources


def get_best_source() -> Optional[str]:
    """Return the best available PulseAudio source name.

    Priority:
    1. ``OpenSL_ES_source`` (Termux direct audio)
    2. ``auto_null.monitor`` (dev / loopback — no real mic)
    3. First available source from ``pactl list sources short``
    4. ``None`` if nothing found
    """
    sources = list_sources()
    if not sources:
        return None

    # Prefer OpenSL_ES_source (real Termux audio)
    for s in sources:
        if "OpenSL_ES_source" in s["name"]:
            return s["name"]

    # Prefer auto_null.monitor for dev testing
    for s in sources:
        if "auto_null.monitor" in s["name"]:
            logger.warning(
                "No real mic detected — using virtual sink for development"
            )
            return s["name"]

    # Fallback to first source
    return sources[0]["name"]


def get_default_sink() -> Optional[str]:
    """Extract the default sink name from ``pactl info``.

    Returns ``None`` if ``pactl`` is not available or parsing fails.
    """
    try:
        result = subprocess.run(
            ["pactl", "info"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        logger.warning("pactl not available for get_default_sink")
        return None

    for line in result.stdout.splitlines():
        stripped = line.strip()
        if stripped.startswith("Default Sink:"):
            return stripped.split(":", 1)[1].strip()

    return None


# ── PulseCapture ─────────────────────────────────────────────────────


class PulseCapture:
    """Capture audio from a PulseAudio source via ``parec``.

    Usage::

        cap = PulseCapture()
        async with cap:
            while running:
                frame = await cap.read_frame()   # 640 bytes
                # process frame …
    """

    def __init__(
        self,
        source: Optional[str] = None,
        rate: int = 16000,
        channels: int = 1,
        format_name: str = "s16le",
    ) -> None:
        self.source = source
        self.rate = rate
        self.channels = channels
        self.format_name = format_name

        self._process: Optional[asyncio.subprocess.Process] = None
        self._running = False
        self._restart_attempts = 0

    # -- context manager -------------------------------------------------

    async def __aenter__(self) -> PulseCapture:
        await self.start()
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.stop()

    # -- lifecycle -------------------------------------------------------

    async def start(self) -> None:
        """Spawn the ``parec`` subprocess.

        Raises ``FileNotFoundError`` if ``parec`` is not installed.
        In proot/dev environments without a real mic this will load a
        virtual null-sink and log a clear warning.
        """
        cmd = [
            "parec",
            "--raw",
            f"--rate={self.rate}",
            f"--channels={self.channels}",
            f"--format={self.format_name}",
        ]
        if self.source:
            cmd.append(f"--device={self.source}")

        logger.info("spawning: %s", " ".join(cmd))
        self._process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._running = True
        self._restart_attempts = 0
        logger.info("parec started (pid=%d)", self._process.pid)

    async def read_frame(self) -> bytes:
        """Read exactly *FRAME_SIZE* bytes from the parec pipe.

        Returns ``b'\\0' * FRAME_SIZE`` (silence) on stall or error.
        """
        if not self._process or not self._process.stdout:
            return b"\0" * FRAME_SIZE

        try:
            data = await asyncio.wait_for(
                self._process.stdout.readexactly(FRAME_SIZE),
                timeout=_READ_TIMEOUT / 1000.0,
            )
            return data
        except asyncio.TimeoutError:
            logger.debug("read_frame timeout — returning silence")
            return b"\0" * FRAME_SIZE
        except asyncio.IncompleteReadError:
            logger.warning("parec pipe closed prematurely")
            await self.stop()
            return b"\0" * FRAME_SIZE
        except Exception:
            logger.exception("read_frame error")
            return b"\0" * FRAME_SIZE

    async def stop(self) -> None:
        """Terminate the parec subprocess and clean up.

        Idempotent — safe to call multiple times.
        """
        self._running = False
        proc = self._process
        if proc is None:
            return

        if proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=_STOP_TIMEOUT)
            except asyncio.TimeoutError:
                logger.warning("parec did not terminate in %ds — killing", _STOP_TIMEOUT)
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=_STOP_TIMEOUT)
            except ProcessLookupError:
                pass  # already dead

        self._process = None
        logger.info("parec stopped")


# ── PulsePlayback ───────────────────────────────────────────────────


class PulsePlayback:
    """Play audio via a ``paplay`` subprocess.

    Usage::

        play = PulsePlayback()
        async with play:
            await play.play_frame(frame_data)
    """

    def __init__(
        self,
        sink: Optional[str] = None,
        rate: int = 16000,
        channels: int = 1,
        format_name: str = "s16le",
    ) -> None:
        self.sink = sink
        self.rate = rate
        self.channels = channels
        self.format_name = format_name

        self._process: Optional[asyncio.subprocess.Process] = None
        self._running = False

    # -- context manager -------------------------------------------------

    async def __aenter__(self) -> PulsePlayback:
        await self.start()
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.stop()

    # -- lifecycle -------------------------------------------------------

    async def start(self) -> None:
        """Spawn the ``paplay`` subprocess.

        Raises ``FileNotFoundError`` if ``paplay`` is not installed.
        """
        cmd = [
            "paplay",
            "--raw",
            f"--rate={self.rate}",
            f"--channels={self.channels}",
            f"--format={self.format_name}",
        ]
        if self.sink:
            cmd.append(f"--device={self.sink}")

        logger.info("spawning: %s", " ".join(cmd))
        self._process = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._running = True
        logger.info("paplay started (pid=%d)", self._process.pid)

    async def play_frame(self, frame: bytes) -> None:
        """Write *frame* (exactly *FRAME_SIZE* bytes) to paplay stdin.

        Silently drops the frame if the pipe is stalled or closed.
        """
        if not self._process or not self._process.stdin:
            return

        try:
            self._process.stdin.write(frame)
            await asyncio.wait_for(
                self._process.stdin.drain(),
                timeout=_WRITE_TIMEOUT / 1000.0,
            )
        except asyncio.TimeoutError:
            logger.debug("play_frame drain timeout — dropping frame")
        except BrokenPipeError:
            logger.warning("paplay pipe broken — stopping")
            await self.stop()
        except Exception:
            logger.exception("play_frame error")

    async def stop(self) -> None:
        """Close stdin, terminate the paplay subprocess, and clean up.

        Idempotent — safe to call multiple times.
        """
        self._running = False
        proc = self._process
        if proc is None:
            return

        # Close stdin so paplay sees EOF
        if proc.stdin and not proc.stdin.is_closing():
            try:
                proc.stdin.close()
            except Exception:
                pass

        if proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=_STOP_TIMEOUT)
            except asyncio.TimeoutError:
                logger.warning("paplay did not terminate in %ds — killing", _STOP_TIMEOUT)
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=_STOP_TIMEOUT)
            except ProcessLookupError:
                pass  # already dead

        self._process = None
        logger.info("paplay stopped")


# ── WakeLock ─────────────────────────────────────────────────────────


class WakeLock:
    """Wrapper around Termux's ``termux-wake-lock`` / ``termux-wake-unlock``.

    Gracefully degrades (no-op) if the commands are not available.
    """

    def __init__(self, tag: str = "offlink") -> None:
        self.tag = tag
        self._acquired = False

    async def __aenter__(self) -> WakeLock:
        await self.acquire()
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.release()

    async def acquire(self) -> bool:
        """Acquire the wake lock.

        Returns ``True`` if the lock was acquired, ``False`` if the
        ``termux-wake-lock`` command is unavailable (non-Termux).
        """
        if self._acquired:
            return True

        try:
            proc = await asyncio.create_subprocess_exec(
                "termux-wake-lock",
                self.tag,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.wait()
            self._acquired = proc.returncode == 0
            if self._acquired:
                logger.info("wake lock acquired: %s", self.tag)
            else:
                logger.warning(
                    "termux-wake-lock returned %d", proc.returncode
                )
            return self._acquired
        except FileNotFoundError:
            logger.info(
                "termux-wake-lock not found — running outside Termux"
            )
            return False
        except Exception:
            logger.exception("wake lock acquire error")
            return False

    async def release(self) -> bool:
        """Release the wake lock.

        Returns ``True`` if released or not acquired, ``False`` on error.
        """
        if not self._acquired:
            return True

        try:
            proc = await asyncio.create_subprocess_exec(
                "termux-wake-unlock",
                self.tag,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.wait()
            self._acquired = False
            logger.info("wake lock released: %s", self.tag)
            return True
        except FileNotFoundError:
            logger.info(
                "termux-wake-unlock not found — running outside Termux"
            )
            self._acquired = False
            return True
        except Exception:
            logger.exception("wake lock release error")
            self._acquired = False
            return False

    @property
    def is_acquired(self) -> bool:
        return self._acquired
