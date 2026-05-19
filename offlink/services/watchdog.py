"""PulseAudio watchdog — monitors and automatically restarts PulseAudio if it crashes.

Provides an asyncio-based periodic health checker that runs ``pactl info``
to detect when the PulseAudio daemon has died, attempts restart with
configurable backoff, and fires callbacks on crash/restore events.
"""

import asyncio
import time
import logging
from typing import Optional, Callable

logger = logging.getLogger(__name__)

# ── backoff constants ──────────────────────────────────────────────────────
_MAX_RESTART_WINDOW = 30       # seconds
_MAX_RESTART_ATTEMPTS = 3
_BACKOFF_DELAY = 60            # seconds to wait after hitting max retries
_RESTART_BACKOFF = [0.5, 1.0, 2.0]  # exponential backoff sequence (seconds)


class Watchdog:
    """PulseAudio health monitor with automatic restart.

    Typical usage::

        watchdog = Watchdog()
        watchdog.on_pa_crashed = lambda: print("PA crashed!")
        watchdog.on_pa_restored = lambda: print("PA restored!")
        await watchdog.start(interval=5.0)
        # … later …
        await watchdog.stop()
    """

    def __init__(self) -> None:
        # ── callbacks (simple callable attributes) ────────────────
        self.on_pa_crashed: Optional[Callable[[], None]] = None
        self.on_pa_restored: Optional[Callable[[], None]] = None

        # ── internal state ────────────────────────────────────────
        self._running = False
        self._task: Optional[asyncio.Task[None]] = None
        self._lock = asyncio.Lock()

        # ── crash / restart tracking ──────────────────────────────
        self._crash_count = 0
        self._last_restart: Optional[float] = None
        self._restart_times: list[float] = []
        self._was_alive = True  # track previous health state
        self._on_pa_restored_callbacks: list[Callable[[], None]] = []

    # ── public properties ─────────────────────────────────────────

    @property
    def crash_count(self) -> int:
        """Number of PulseAudio crashes detected since the watchdog started."""
        return self._crash_count

    @property
    def last_restart(self) -> Optional[float]:
        """Unix timestamp of the most recent restart attempt, or *None*."""
        return self._last_restart

    # ── lifecycle ─────────────────────────────────────────────────

    async def start(self, interval: float = 5.0) -> None:
        """Begin periodic PulseAudio health checks.

        Parameters
        ----------
        interval:
            Seconds between health checks (default 5.0).
        """
        if self._running:
            logger.warning("Watchdog already running — start() ignored.")
            return
        self._running = True
        self._was_alive = await self.is_pa_running()
        self._task = asyncio.create_task(self._run_loop(interval))
        logger.info(
            "Watchdog started (interval=%.1fs, initial_state=%s)",
            interval,
            "alive" if self._was_alive else "dead",
        )

    async def stop(self) -> None:
        """Stop monitoring and kill the PulseAudio daemon if running.

        Kills the background checker task, then sends SIGTERM to the
        PulseAudio daemon.  If PA doesn't exit within 3 seconds it is
        force-killed with SIGKILL.
        """
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

        # SIGTERM → 3s → SIGKILL fallback for PulseAudio
        try:
            kill_proc = await asyncio.create_subprocess_exec(
                "pulseaudio",
                "--kill",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(kill_proc.wait(), timeout=3.0)
                # Verify PA actually stopped
                if await self.is_pa_running():
                    logger.warning(
                        "PulseAudio still running after SIGTERM — sending SIGKILL"
                    )
                    force = await asyncio.create_subprocess_exec(
                        "pkill",
                        "-9",
                        "pulseaudio",
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await force.wait()
            except asyncio.TimeoutError:
                logger.warning(
                    "pulseaudio --kill timed out — sending SIGKILL via pkill -9"
                )
                force = await asyncio.create_subprocess_exec(
                    "pkill",
                    "-9",
                    "pulseaudio",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await force.wait()
        except FileNotFoundError:
            pass
        except Exception:
            logger.exception("Error killing PulseAudio during stop")

        logger.info("Watchdog stopped.")

    # ── health checks ─────────────────────────────────────────────

    async def is_pa_running(self) -> bool:
        """Return ``True`` if the PulseAudio daemon is reachable.

        Checks by running ``pactl info`` — returns ``True`` when the
        exit code is 0.

        The check has a 5-second timeout; if ``pactl`` hangs the method
        returns ``False`` and kills the stuck process.
        """
        try:
            proc = await asyncio.create_subprocess_exec(
                "pactl",
                "info",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            code = await asyncio.wait_for(proc.wait(), timeout=5.0)
            return code == 0
        except asyncio.TimeoutError:
            logger.warning("pactl info timed out (5s) — killing process")
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            return False
        except FileNotFoundError:
            # pactl not installed — treat as PA not running
            logger.error("pactl not found — cannot check PulseAudio status.")
            return False
        except Exception:
            logger.exception("Unexpected error checking PulseAudio status.")
            return False

    async def restart_pa(self) -> bool:
        """Kill and restart the PulseAudio daemon.

        Runs ``pulseaudio --kill`` followed by
        ``pulseaudio --start --exit-idle-time=-1``.

        Returns ``True`` if the daemon was successfully restarted and
        is reachable, ``False`` otherwise.
        """
        async with self._lock:
            try:
                # 1. kill existing daemon
                logger.info("Killing PulseAudio daemon…")
                kill_proc = await asyncio.create_subprocess_exec(
                    "pulseaudio",
                    "--kill",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await kill_proc.wait()

                # brief settle time
                await asyncio.sleep(0.5)

                # 2. start fresh daemon (no idle exit)
                logger.info("Starting PulseAudio daemon…")
                start_proc = await asyncio.create_subprocess_exec(
                    "pulseaudio",
                    "--start",
                    "--exit-idle-time=-1",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                code = await start_proc.wait()

                if code != 0:
                    logger.error("pulseaudio --start exited with code %d", code)
                    return False

                # 3. wait briefly and confirm it's alive
                await asyncio.sleep(1.0)
                alive = await self.is_pa_running()

                if alive:
                    self._last_restart = time.time()
                    self._restart_times.append(self._last_restart)
                    logger.info("PulseAudio successfully restarted.")
                else:
                    logger.error("PulseAudio not reachable after restart.")

                return alive

            except FileNotFoundError:
                logger.error("pulseaudio binary not found — cannot restart.")
                return False
            except Exception:
                logger.exception("Unexpected error restarting PulseAudio.")
                return False

    # ── backoff helpers ───────────────────────────────────────────

    def _is_backing_off(self) -> bool:
        """Check whether we have exceeded the restart budget.

        Returns ``True`` if the last *N* restarts all occurred within
        the last ``_MAX_RESTART_WINDOW`` seconds, signalling that we
        should wait before trying again.
        """
        if len(self._restart_times) < _MAX_RESTART_ATTEMPTS:
            return False
        # only consider the most recent N attempts
        recent = self._restart_times[-_MAX_RESTART_ATTEMPTS:]
        return (recent[-1] - recent[0]) < _MAX_RESTART_WINDOW

    def _reset_restart_tracker(self) -> None:
        """Clear the restart timestamp window.

        Called after a successful *backoff* wait so that the next
        crash gets a fresh attempt budget.
        """
        self._restart_times.clear()

    # ── internal loop ─────────────────────────────────────────────

    async def _run_loop(self, interval: float) -> None:
        """Background checker coroutine.

        Periodically calls ``is_pa_running()`` and reacts to state
        transitions (alive → dead triggers restart; dead → alive
        triggers ``on_pa_restored`` callback).
        """
        while self._running:
            try:
                await self._tick(interval)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Unhandled error in watchdog loop — continuing.")

    async def _tick(self, interval: float) -> None:
        """Single health-check cycle."""
        alive = await self.is_pa_running()

        # ── transition: alive → dead (crash detected) ────────
        if self._was_alive and not alive:
            self._crash_count += 1
            logger.warning(
                "PulseAudio crash detected (#%d).", self._crash_count
            )
            self._was_alive = False

            # fire crash callbacks
            for cb_name in ("on_pa_crashed", "on_pa_crash"):
                cb = getattr(self, cb_name, None)
                if cb is not None:
                    try:
                        cb()
                    except Exception:
                        logger.exception("%s callback failed.", cb_name)

            # attempt restart (respecting backoff)
            if self._is_backing_off():
                logger.warning(
                    "Restart budget exhausted — backing off %d s.",
                    _BACKOFF_DELAY,
                )
                await asyncio.sleep(_BACKOFF_DELAY)
                self._reset_restart_tracker()

            restored = await self.restart_pa()

            # ── transition: dead → alive (restore detected) ──
            if restored:
                self._was_alive = True
                # Fire on_pa_restored callbacks
                for cb in self._on_pa_restored_callbacks:
                    try:
                        cb()
                    except Exception:
                        logger.exception("on_pa_restored callback failed.")
                if self.on_pa_restored is not None:
                    try:
                        self.on_pa_restored()
                    except Exception:
                        logger.exception("on_pa_restored callback failed.")

        # ── update state if alive ────────────────────────────
        elif alive:
            self._was_alive = True

        # wait for next check interval
        await asyncio.sleep(interval)
