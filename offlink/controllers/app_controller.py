"""AppController — top-level orchestrator wiring all services and controllers.

Initialises, starts, and shuts down the full OffLink application stack:

1. **Core services** — room, transport, call, chat
2. **Sub-controllers** — room, call, chat (wired from services)
3. **Command routing** — dispatches ``/cmd args`` to the correct controller
"""

from __future__ import annotations

import logging

from offlink.controllers.call_controller import CallController
from offlink.controllers.chat_controller import ChatController
from offlink.controllers.room_controller import RoomController
from offlink.services.audio_pa import PulseCapture, PulsePlayback
from offlink.services.call_service import CallService
from offlink.services.chat import ChatService
from offlink.services.codec import VoiceCodec
from offlink.services.mixer import AudioMixer
from offlink.services.room_service import RoomService

logger = logging.getLogger(__name__)

# ── Routing table: command prefix -> controller name ──────────────────

_ROOM_CMDS = frozenset({"/join", "/leave", "/status", "/list"})
_CALL_CMDS = frozenset({"/call", "/hangup", "/mute", "/answer"})
_CHAT_CMDS = frozenset({"/say", "/broadcast", "/history"})


class AppController:
    """Top-level application orchestrator.

    Creates and wires all OffLink services and sub-controllers.
    Provides lifecycle methods (``start`` / ``shutdown``) and a
    central ``handle_command`` dispatcher.

    Usage::

        app = AppController(name="rider1")
        await app.start()
        await app.handle_command("/join", ["group-ride"])
        await app.handle_command("/call", ["rider2"])
        await app.shutdown()
    """

    def __init__(self, name: str = "rider1") -> None:
        """Initialise the application controller.

        Args:
            name: Display name for this peer (default ``"rider1"``).
        """
        self._name = name

        # ── Services (created in start()) ─────────────────────────
        self._room: RoomService | None = None
        self._call: CallService | None = None
        self._chat: ChatService | None = None
        self._capture: PulseCapture | None = None
        self._playback: PulsePlayback | None = None
        self._codec: VoiceCodec | None = None
        self._mixer: AudioMixer | None = None

        # ── Sub-controllers (created in start()) ──────────────────
        self._controllers: dict[str, object] = {}

        # ── Lifecycle ─────────────────────────────────────────────
        self._running = False

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def name(self) -> str:
        """Return the peer display name."""
        return self._name

    @property
    def is_running(self) -> bool:
        """``True`` if the controller and its services are active."""
        return self._running

    async def start(self) -> None:
        """Initialise all services and sub-controllers.

        1. Creates ``RoomService`` (with injected ``TransportService``).
        2. Creates audio pipeline: ``VoiceCodec``, ``AudioMixer``,
           ``PulseCapture``, ``PulsePlayback``.
        3. Creates ``CallService`` (wired to transport + audio).
        4. Creates ``ChatService`` (wired to transport).
        5. Creates sub-controllers (room, call, chat).
        6. Sets ``_running = True``.

        Raises:
            RuntimeError: If already running.
        """
        if self._running:
            raise RuntimeError("AppController is already running")

        logger.info("Starting AppController (name=%s)", self._name)

        # ── 1. Core services ──────────────────────────────────────
        self._codec = VoiceCodec()
        self._mixer = AudioMixer()

        self._room = RoomService(self._name)

        # The transport is embedded in RoomService — access it via
        # the service's internal attribute for wiring.
        transport = getattr(self._room, "_transport", None)

        # ── 2. Audio devices ──────────────────────────────────────
        self._capture = PulseCapture()
        self._playback = PulsePlayback()

        # ── 3. Call service ───────────────────────────────────────
        self._call = CallService(
            transport=transport,
            capture=self._capture,
            playback=self._playback,
            codec=self._codec,
            mixer=self._mixer,
        )

        # ── 4. Chat service ───────────────────────────────────────
        self._chat = ChatService()
        self._chat.transport = transport

        # Wire the chat service into the transport's on_chat_frame
        # _after_ CallService has installed its interceptor, so that
        # call messages are consumed first and non-call messages
        # reach the ChatService.
        if transport is not None:
            self._wire_chat_receive(transport)

        # ── 5. Sub-controllers ────────────────────────────────────
        self._controllers["room"] = RoomController(self._room)
        self._controllers["call"] = CallController(self._call, self._room)
        self._controllers["chat"] = ChatController(self._chat)

        # Build peer name→id map for the chat controller
        self._sync_peer_map()

        self._running = True
        logger.info("AppController started successfully")

    async def shutdown(self) -> None:
        """Gracefully shut down all services in reverse order.

        1. Stop call (hangup if active).
        2. Leave room.
        3. Clear controllers.
        4. Set ``_running = False``.
        """
        if not self._running:
            return

        logger.info("Shutting down AppController")

        # Reverse order: controllers → call → room
        self._controllers.clear()

        # End any active call first
        if self._call is not None and self._call.is_in_call:
            try:
                await self._call.hangup()
            except Exception:
                logger.exception("Error hanging up call during shutdown")

        # Leave the room
        if self._room is not None and self._room.is_connected:
            try:
                await self._room.leave_room()
            except Exception:
                logger.exception("Error leaving room during shutdown")

        # Close audio devices
        if self._capture is not None:
            try:
                await self._capture.stop()
            except Exception:
                logger.exception("Error stopping capture device")

        if self._playback is not None:
            try:
                await self._playback.stop()
            except Exception:
                logger.exception("Error stopping playback device")

        self._call = None
        self._chat = None
        self._room = None
        self._capture = None
        self._playback = None
        self._codec = None
        self._mixer = None
        self._running = False

        logger.info("AppController shut down")

    async def handle_command(
        self,
        cmd: str,
        args: list[str] | None = None,
    ) -> dict:
        """Route a command to the appropriate sub-controller.

        Commands are dispatched based on their prefix:

        * ``/join``, ``/leave``, ``/status``, ``/list`` → ``room``
        * ``/call``, ``/hangup``, ``/mute``, ``/answer`` → ``call``
        * ``/say``, ``/broadcast``, ``/history`` → ``chat``

        Args:
            cmd: The command string (e.g. ``"/join"``).
            args: Optional list of arguments.  Defaults to ``[]``.

        Returns:
            A dict with either ``{"status": ..., ...}`` on success or
            ``{"error": ...}`` on failure.
        """
        if not self._running:
            return {"error": "AppController is not running"}

        if args is None:
            args = []

        # Maintain the peer map so chat controller can resolve names
        self._sync_peer_map()

        # Route to the correct sub-controller
        if cmd in _ROOM_CMDS:
            ctrl = self._controllers.get("room")
            if ctrl is None:
                return {"error": "Room controller not initialised"}
            return await ctrl.handle(cmd, args)

        if cmd in _CALL_CMDS:
            ctrl = self._controllers.get("call")
            if ctrl is None:
                return {"error": "Call controller not initialised"}
            return await ctrl.handle(cmd, args)

        if cmd in _CHAT_CMDS:
            ctrl = self._controllers.get("chat")
            if ctrl is None:
                return {"error": "Chat controller not initialised"}
            return await ctrl.handle(cmd, args)

        return {"error": f"Unknown command: {cmd}"}

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _wire_chat_receive(self, transport: object) -> None:
        """Install a chat-frame handler that feeds ``ChatService.receive_message``.

        This wraps the transport's ``on_chat_frame`` to pass non-call
        messages (already filtered by ``CallService``'s interceptor) to
        the ``ChatService``.
        """
        # Find the current on_chat_frame.  After CallService.__init__,
        # this should be CallService._on_chat_frame.
        orig = getattr(transport, "on_chat_frame", None)

        async def _chat_frame_handler(peer_id: str, payload: bytes) -> None:
            """Async wrapper around ChatService.receive_message."""
            try:
                import json
                data = json.loads(payload.decode("utf-8"))
                text = data.get("content", payload.decode("utf-8", errors="replace"))
            except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
                text = payload.decode("utf-8", errors="replace")

            self._chat.receive_message(peer_id, text)

        # We store the original (from CallService) and chain:
        # transport.on_chat_frame → CallService's interceptor → our handler
        if orig is not None:
            # orig is CallService._on_chat_frame which forwards to
            # _orig_chat_callback (which was the transport's original).
            # We need to hook in after the CallService interceptor.
            # The simplest approach: wrap the transport's original callback.
            # But CallService already stored it. So we set up a new
            # chain: our handler gets called from the original transport
            # callback for non-call messages.

            # Actually — CallService._on_chat_frame already forwards
            # non-call frames to _orig_chat_callback (which is the
            # transport's pre-CallService callback).  We replace that
            # with our handler chain.
            cs = self._call
            if cs is not None:
                # Set ChatService as the final handler in the chain
                cs._orig_chat_callback = _chat_frame_handler
                logger.debug("Chat receive wired into call interceptor chain")
        else:
            transport.on_chat_frame = _chat_frame_handler

    def _sync_peer_map(self) -> None:
        """Refresh the peer name→id map on the chat controller.

        Called before every ``handle_command`` to ensure the chat
        controller can resolve peer names to IDs.
        """
        chat_ctrl = self._controllers.get("chat")
        if chat_ctrl is None:
            return
        if self._room is None:
            return

        members = self._room.get_members()
        chat_ctrl.peer_map = {m.name: m.id for m in members if m.id and m.name}