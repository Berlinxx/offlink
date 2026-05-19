#!/usr/bin/env python3
"""OffLink - P2P Voice Intercom"""
import argparse
import asyncio
import atexit
import logging
import os
import signal
import subprocess
import sys

from offlink.config import Config

logger = logging.getLogger(__name__)

# ── Global cleanup state ────────────────────────────────────────────────
_cleanup_done = False
_subprocesses: list[subprocess.Popen] = []
_open_sockets: list = []


def _cleanup() -> None:
    """Global cleanup: kill subprocesses, close sockets, termux-wake-unlock.

    Registered with both ``signal`` handlers and ``atexit`` for maximum
    coverage.
    """
    global _cleanup_done
    if _cleanup_done:
        return
    _cleanup_done = True

    print()  # ensure newline after ^C
    logger.info("Shutting down OffLink...")

    # Kill tracked subprocesses
    for proc in _subprocesses:
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass
    _subprocesses.clear()

    # Close tracked sockets
    for sock in _open_sockets:
        try:
            sock.close()
        except OSError:
            pass
    _open_sockets.clear()

    # Termux wake lock cleanup (best-effort)
    try:
        subprocess.run(
            ["termux-wake-unlock"],
            capture_output=True,
            timeout=3,
        )
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        pass  # not running in Termux, ignore

    logger.info("OffLink shutdown complete.")


def _signal_handler(sig: int, _frame) -> None:  # noqa: ANN001
    """Handle SIGINT / SIGTERM by running cleanup and exiting."""
    signame = signal.Signals(sig).name
    logger.info("Received %s — shutting down...", signame)
    _cleanup()
    sys.exit(0)


# Register signal handlers and atexit fallback
signal.signal(signal.SIGINT, _signal_handler)
signal.signal(signal.SIGTERM, _signal_handler)
atexit.register(_cleanup)


def _track_subprocess(args: list[str], **kwargs) -> subprocess.Popen:  # noqa: ANN003
    """Create a subprocess tracked for cleanup."""
    proc = subprocess.Popen(args, **kwargs)
    _subprocesses.append(proc)
    return proc


def _track_socket(sock) -> None:  # noqa: ANN001
    """Register a socket for cleanup."""
    _open_sockets.append(sock)


def main() -> None:
    parser = argparse.ArgumentParser(description="OffLink P2P Intercom")
    parser.add_argument("--name", type=str, help="Peer name")
    parser.add_argument("--config", type=str, default=None, help="Config path (~/.offlink/config.yaml)")
    parser.add_argument("--web", action="store_true", help="Enable browser dashboard")
    parser.add_argument("--port", type=int, default=None, help="Voice port")
    parser.add_argument("--chat-port", type=int, default=None, help="Chat port")
    parser.add_argument("--web-port", type=int, default=None, help="Dashboard port")
    parser.add_argument("--role", type=str, choices=["auto", "HOTSPOT", "CLIENT"], default=None, help="Peer role")
    parser.add_argument("--mute", action="store_true", help="Start muted")
    args = parser.parse_args()

    # Build a dict of non-None CLI overrides to pass into Config.load()
    cli_overrides = {
        "name": args.name,
        "role": args.role,
        "voice_port": args.port,
        "chat_port": getattr(args, "chat_port", None),
        "web_port": getattr(args, "web_port", None),
        "web_dashboard": args.web if args.web else None,
        "mute_on_start": args.mute if args.mute else None,
    }
    # Strip keys whose value is *still* None
    cli_overrides = {k: v for k, v in cli_overrides.items() if v is not None}

    config = Config.load(path=args.config, cli_args=cli_overrides)

    print(f"📞 OffLink v{__import__('offlink').__version__}")
    print(f"   Name: {config.name}")
    print(f"   Port: {config.voice_port}/{config.chat_port}")
    print(f"   Web: {'enabled' if config.web_dashboard else 'disabled'}")
    print("   (run with --help for options)")

    # TODO: AppController.start() will be wired up in Wave 2


if __name__ == "__main__":
    main()
