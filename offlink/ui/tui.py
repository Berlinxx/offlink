"""
OffLink TUI — ANSI-escape based CLI interface for peer-to-peer voice chat.

Uses only ANSI escape codes (no curses/urwid/rich dependency)
with asyncio event loop add_reader() for non-blocking keyboard input.

Screen layout:
  Line 1:   Status bar (always visible)
  Line 2:   Separator
  Lines 3-4: Call banner area (only visible during incoming call)
  Lines 5-9: Quality table (peer signal/loss/jitter/bitrate)
  Lines 10+: Chat message area (scrollable)
  Bottom:    Command input line
"""

import asyncio
import sys
import time
from dataclasses import dataclass, field
from typing import Optional, Callable


# ── ANSI escape helpers ──────────────────────────────────────────────────────

CSI = "\033["
RESET = f"{CSI}0m"

def _clear() -> str:
    """Clear entire screen and move cursor home."""
    return f"{CSI}H{CSI}J"

def _cursor_hide() -> str:
    return f"{CSI}?25l"

def _cursor_show() -> str:
    return f"{CSI}?25h"

def _cursor_at(row: int, col: int = 1) -> str:
    return f"{CSI}{row};{col}H"

def _erase_line() -> str:
    return f"{CSI}K"

def _bold(s: str) -> str:
    return f"{CSI}1m{s}{CSI}22m"

def _dim(s: str) -> str:
    return f"{CSI}2m{s}{CSI}22m"

def _fg(r: int, g: int, b: int) -> str:
    return f"{CSI}38;2;{r};{g};{b}m"

def _bg(r: int, g: int, b: int) -> str:
    return f"{CSI}48;2;{r};{g};{b}m"

def _styled(text: str, fg: tuple[int, int, int],
            bg: tuple[int, int, int], bold: bool = False) -> str:
    s = f"{_bg(*bg)}{_fg(*fg)}"
    if bold:
        s += f"{CSI}1m"
    s += text
    if bold:
        s += f"{CSI}22m"
    s += RESET
    return s


# ── Colour palettes ──────────────────────────────────────────────────────────

C_STATUSBAR_BG = (30, 40, 50)
C_STATUSBAR_FG = (180, 200, 220)
C_CALL_BG = (50, 30, 20)
C_CALL_FG = (255, 200, 100)
C_QUALITY_HEADER_BG = (25, 35, 45)
C_QUALITY_FG = (150, 220, 150)
C_CHAT_FG = (200, 200, 200)
C_INPUT_BG = (20, 20, 30)
C_HELP_FG = (255, 255, 150)
C_ERROR_FG = (255, 100, 100)
C_INFO_FG = (100, 200, 255)


# ── Screen layout constants (1-indexed rows) ──────────────────────────────────

ROW_STATUS = 1
ROW_SEPARATOR = 2
ROW_CALL_START = 3
ROW_CALL_HEIGHT = 2
ROW_CALL_END = ROW_CALL_START + ROW_CALL_HEIGHT - 1    # 4
ROW_QUALITY_START = 5
ROW_QUALITY_HEIGHT = 5
ROW_QUALITY_END = ROW_QUALITY_START + ROW_QUALITY_HEIGHT - 1  # 9
ROW_CHAT_START = 10
OFF_INPUT_FROM_BOTTOM = 2  # input line is this many lines above screen bottom


# ── Internal data classes ────────────────────────────────────────────────────

@dataclass
class _StatusData:
    name: str = ""
    role: str = ""
    room: str = ""
    peers: int = 0
    call_duration: Optional[int] = None  # seconds, None = not in call

@dataclass
class _IncomingCall:
    peer_name: str = ""
    auto_accept_delay: int = 5
    start_time: float = 0.0

@dataclass
class _PeerQuality:
    name: str = ""
    signal: int = 0
    loss: float = 0.0
    jitter: float = 0.0
    bitrate: int = 0


# ═══════════════════════════════════════════════════════════════════════════════
# TUI
# ═══════════════════════════════════════════════════════════════════════════════

class TUI:
    """Terminal UI for OffLink using pure ANSI escape codes.

    Provides a multi-panel terminal layout:
      - Status bar (line 1)
      - Incoming call banner (lines 3-4, auto-timed countdown)
      - Quality table (lines 5-9, peer stats)
      - Chat message area (lines 10+)
      - Input line (near bottom)

    Keyboard input is non-blocking via ``asyncio.get_event_loop().add_reader()``.

    Key presses are dispatched through the ``on_key`` callable attribute.
    """

    # ── Lifecycle ──────────────────────────────────────────────────────────

    def __init__(self) -> None:
        self.on_key: Optional[Callable[[str], None]] = None

        # Status bar data
        self._status = _StatusData()

        # Incoming call overlay
        self._incoming: Optional[_IncomingCall] = None

        # Chat messages (newest appended)
        self._messages: list[str] = []

        # Quality table
        self._quality: list[_PeerQuality] = []

        # Input line buffer
        self._input_text: str = ""

        # State
        self._running = False
        self._reader_registered = False
        self._term_height = 24
        self._term_width = 80

    # ── Public mutators ───────────────────────────────────────────────────

    def set_status(self, name: str = "", role: str = "",
                   room: str = "", peers: int = 0,
                   call_duration: Optional[int] = None) -> None:
        """Update the status bar. Safe to call before :meth:`start`."""
        self._status.name = name
        self._status.role = role
        self._status.room = room
        self._status.peers = peers
        self._status.call_duration = call_duration
        if self._running:
            self._draw_status()

    def show_incoming_call(self, peer_name: str,
                           auto_accept_delay: int = 5) -> None:
        """Display the incoming call banner."""
        self._incoming = _IncomingCall(
            peer_name=peer_name,
            auto_accept_delay=auto_accept_delay,
            start_time=time.time(),
        )
        if self._running:
            self._draw_call_banner()

    def hide_incoming_call(self) -> None:
        """Hide the incoming call banner."""
        self._incoming = None
        if self._running:
            self._erase_call_banner()

    def add_chat_message(self, peer_name: str, text: str) -> None:
        """Append a chat message to the scrollable message area."""
        self._messages.append(f"<{peer_name}> {text}")
        if self._running:
            self._draw_chat()

    def update_quality_table(self, peers_data: list[dict]) -> None:
        """Update per-peer quality statistics.

        Each dict in *peers_data* should have keys:
        ``name``, ``signal``, ``loss``, ``jitter``, ``bitrate``.
        """
        self._quality = [
            _PeerQuality(
                name=p.get("name", "?"),
                signal=p.get("signal", 0),
                loss=p.get("loss", 0.0),
                jitter=p.get("jitter", 0.0),
                bitrate=p.get("bitrate", 0),
            )
            for p in peers_data
        ]
        if self._running:
            self._draw_quality()

    # ── Start / Stop ────────────────────────────────────────────────────

    def start(self) -> None:
        """Enter TUI mode: clear screen, hide cursor, start keyboard reader."""
        self._term_height, self._term_width = self._term_size()
        self._running = True

        sys.stdout.write(_clear())
        sys.stdout.write(_cursor_hide())
        self._full_redraw()
        sys.stdout.flush()

        # Configure stdin for emoji support
        try:
            sys.stdin.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

        if not self._reader_registered:
            loop = asyncio.get_event_loop()
            loop.add_reader(sys.stdin.fileno(), self._on_stdin)
            self._reader_registered = True

    def stop(self) -> None:
        """Leave TUI mode: restore cursor, stop keyboard reader."""
        self._running = False
        if self._reader_registered:
            try:
                loop = asyncio.get_event_loop()
                loop.remove_reader(sys.stdin.fileno())
            except (ValueError, RuntimeError):
                pass
            self._reader_registered = False

        sys.stdout.write(_cursor_show())
        sys.stdout.write(f"\nOffLink TUI stopped.\n")
        sys.stdout.flush()

    # ── Terminal helpers ────────────────────────────────────────────────

    @staticmethod
    def _term_size() -> tuple[int, int]:
        try:
            import os
            sz = os.get_terminal_size()
            return sz.lines, sz.columns
        except (ValueError, OSError):
            return 24, 80

    # ── Full redraw ─────────────────────────────────────────────────────

    def _full_redraw(self) -> None:
        self._draw_status()
        self._draw_separator()
        if self._incoming:
            self._draw_call_banner()
        else:
            self._erase_call_banner()
        self._draw_quality()
        self._draw_chat()
        self._draw_input()

    # ── Draw helpers ────────────────────────────────────────────────────

    def _draw_status(self) -> None:
        s = self._status
        label = s.name or "OffLink"
        role = f" ({s.role})" if s.role else ""
        room = f" | Room: {s.room}" if s.room else ""
        peers = f" | {s.peers} peer{'s' if s.peers != 1 else ''}"

        dur = s.call_duration
        if dur is not None:
            m, sec = divmod(dur, 60)
            call = f" | Call: {m:02d}:{sec:02d}"
        else:
            call = ""

        line = f" [OffLink] {label}{role}{room}{peers}{call} "
        line = line[:self._term_width - 1]

        text = _styled(line, C_STATUSBAR_FG, C_STATUSBAR_BG, bold=True)
        sys.stdout.write(f"{_cursor_at(ROW_STATUS)}{_erase_line()}{text}")
        sys.stdout.flush()

    def _draw_separator(self) -> None:
        sep = "─" * (self._term_width - 1)
        sys.stdout.write(f"{_cursor_at(ROW_SEPARATOR)}{_erase_line()}"
                         f"{_dim(sep)}{RESET}")
        sys.stdout.flush()

    def _draw_call_banner(self) -> None:
        if not self._incoming:
            return
        inc = self._incoming
        elapsed = time.time() - inc.start_time
        remaining = max(0, inc.auto_accept_delay - int(elapsed))
        name = inc.peer_name

        line1 = f" 📞 Incoming call from {_bold(name)}..."
        line2 = f"    [a]nswer  [r]eject  (auto in {remaining}s)"

        styled1 = _styled(line1, C_CALL_FG, C_CALL_BG, bold=True)
        styled2 = _styled(line2, C_CALL_FG, C_CALL_BG)

        sys.stdout.write(f"{_cursor_at(ROW_CALL_START)}{_erase_line()}{styled1}")
        sys.stdout.write(f"{_cursor_at(ROW_CALL_END)}{_erase_line()}{styled2}")
        sys.stdout.flush()

    def _erase_call_banner(self) -> None:
        for r in range(ROW_CALL_START, ROW_CALL_END + 1):
            sys.stdout.write(f"{_cursor_at(r)}{_erase_line()}")
        sys.stdout.flush()

    def _draw_quality(self) -> None:
        peers = self._quality

        # Header
        hdr = f"  {'Peer':<16} {'Signal':>8} {'Loss%':>6} {'Jitter':>7} {'Bitrate':>8}"
        sys.stdout.write(f"{_cursor_at(ROW_QUALITY_START)}{_erase_line()}"
                         f"{_styled(hdr, C_QUALITY_FG, C_QUALITY_HEADER_BG, bold=True)}")

        # Rows
        for i in range(ROW_QUALITY_HEIGHT - 1):
            row = ROW_QUALITY_START + 1 + i
            if i < len(peers):
                p = peers[i]
                line = (f"  {p.name:<16} {p.signal:>8} "
                        f"{p.loss:>5.1f}% {p.jitter:>5.1f}ms {p.bitrate:>7d}k")
                text = f"{_fg(*C_QUALITY_FG)}{_dim(line)}{RESET}"
            else:
                text = ""
            sys.stdout.write(f"{_cursor_at(row)}{_erase_line()}{text}")

        sys.stdout.flush()

    def _draw_chat(self) -> None:
        input_row = self._term_height - OFF_INPUT_FROM_BOTTOM
        max_rows = input_row - ROW_CHAT_START

        visible = self._messages[-max_rows:] if max_rows > 0 else []
        for i, msg in enumerate(visible):
            row = ROW_CHAT_START + i
            display = msg[:self._term_width - 2]
            sys.stdout.write(f"{_cursor_at(row)}{_erase_line()}"
                             f"{_fg(*C_CHAT_FG)}{display}{RESET}")

        # Clear remaining chat rows
        for r in range(ROW_CHAT_START + len(visible), input_row):
            sys.stdout.write(f"{_cursor_at(r)}{_erase_line()}")

        sys.stdout.flush()

    def _draw_input(self) -> None:
        input_row = self._term_height - OFF_INPUT_FROM_BOTTOM
        prompt = "> "
        display = prompt + self._input_text
        display = display[:self._term_width - 1]

        sys.stdout.write(f"{_cursor_at(input_row)}{_erase_line()}"
                         f"{_styled(display, (180, 180, 200), C_INPUT_BG)}")

        # Cursor position after prompt + text
        col = min(len(prompt) + len(self._input_text) + 1, self._term_width)
        sys.stdout.write(f"{_cursor_at(input_row, col)}")
        sys.stdout.flush()

    # ── Help overlay ────────────────────────────────────────────────────

    def show_help(self) -> None:
        """Render help overlay in the chat area."""
        help_text = (
            "──── Controls ────\n"
            "  c    Call all peers\n"
            "  h    Hang up current call\n"
            "  m    Toggle mute\n"
            "  s    Say / send message\n"
            "  j    Join room\n"
            "  l    Leave room\n"
            "  ?    Show this help\n"
            "  q    Quit OffLink\n"
            "─────────────────"
        )

        input_row = self._term_height - OFF_INPUT_FROM_BOTTOM
        max_rows = input_row - ROW_CHAT_START

        for i, line in enumerate(help_text.split("\n")):
            if i >= max_rows:
                break
            row = ROW_CHAT_START + i
            is_heading = "───" in line or "───" in line
            if is_heading:
                text = f"{_fg(*C_HELP_FG)}{_bold(line)}{RESET}"
            else:
                text = f"{_fg(*C_HELP_FG)}{_dim(line)}{RESET}"
            sys.stdout.write(f"{_cursor_at(row)}{_erase_line()}{text}")

        sys.stdout.flush()

    # ── Keyboard input (non-blocking) ────────────────────────────────────

    def _on_stdin(self) -> None:
        """Event loop callback when stdin has data."""
        if not self._running:
            return
        try:
            data = sys.stdin.read(1)
            if not data:
                return
        except (OSError, ValueError):
            return

        if self.on_key:
            try:
                self.on_key(data)
            except Exception:
                pass
        else:
            self._default_key_handler(data)

    def _default_key_handler(self, key: str) -> None:
        """Built-in keyboard handler used when ``on_key`` is not set."""
        if key == "?":
            self.show_help()
        elif key == "\n" or key == "\r":
            if self._input_text.strip():
                self.add_chat_message("you", self._input_text.strip())
                self._input_text = ""
                self._draw_input()
        elif key == "\x7f":  # Backspace
            self._input_text = self._input_text[:-1]
            self._draw_input()
        elif key.isprintable():
            self._input_text += key
            self._draw_input()
        else:
            self.add_chat_message("system",
                                  f"Key '{repr(key)}' pressed (no default handler)")


# ═══════════════════════════════════════════════════════════════════════════════
# Module-level convenience
# ═══════════════════════════════════════════════════════════════════════════════

__all__ = ["TUI"]