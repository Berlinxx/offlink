"""ChatController — handles /say, /broadcast, /history commands."""

import logging

from offlink.services.chat import ChatService

logger = logging.getLogger(__name__)


class ChatController:
    """Sub-controller for text chat commands.

    Routes chat-style commands (``/say``, ``/broadcast``, ``/history``)
    to the underlying ``ChatService``.

    Usage::

        ctrl = ChatController(chat_service)
        result = await ctrl.handle("/say", ["rider2", "Hello!"])
        result = await ctrl.handle("/broadcast", ["Hello everyone!"])
        result = await ctrl.handle("/history", ["10"])
    """

    def __init__(self, chat_service: ChatService) -> None:
        """Initialise the chat controller.

        Args:
            chat_service: The active ``ChatService`` instance.
        """
        self._chat = chat_service

    async def handle(self, cmd: str, args: list[str]) -> dict:
        """Route a command to the appropriate chat action.

        Args:
            cmd: The command string (e.g. ``"/say"``).
            args: Remaining tokens after the command.

        Returns:
            A dict with either ``{"status": ..., "message": ...}`` on
            success or ``{"error": ...}`` on failure.
        """
        try:
            if cmd == "/say":
                return await self._cmd_say(args)
            elif cmd == "/broadcast":
                return await self._cmd_broadcast(args)
            elif cmd == "/history":
                return self._cmd_history(args)
            else:
                return {"error": f"Unknown chat command: {cmd}"}
        except Exception as e:
            logger.exception("ChatController error handling %s", cmd)
            return {"error": str(e)}

    # ------------------------------------------------------------------
    # Command implementations
    # ------------------------------------------------------------------

    async def _cmd_say(self, args: list[str]) -> dict:
        """Send a private message to a specific peer.

        Usage: ``/say <peer_name> <message...>``

        At least two arguments are required: the target peer name and
        the message text (which may contain spaces).
        """
        if len(args) < 2:
            return {
                "error": "Usage: /say <peer_name> <message>",
            }

        peer_name = args[0]
        text = " ".join(args[1:])

        # We need to resolve peer_name to a peer_id.
        # The ChatService doesn't track peers itself — the transport
        # layer handles peer IDs.  For simple CLI usage we store an
        # optional peer map on the controller.
        peer_id = self._resolve_peer(peer_name)
        if peer_id is None:
            return {"error": f"Unknown peer: {peer_name}"}

        await self._chat.send_message(peer_id, text)
        return {
            "status": "ok",
            "message": f"Message sent to {peer_name}",
        }

    async def _cmd_broadcast(self, args: list[str]) -> dict:
        """Broadcast a message to all connected peers.

        Usage: ``/broadcast <message...>``
        """
        if not args:
            return {"error": "Usage: /broadcast <message>"}

        text = " ".join(args)
        await self._chat.broadcast(text)
        return {
            "status": "ok",
            "message": "Message broadcast to all peers",
        }

    def _cmd_history(self, args: list[str]) -> dict:
        """Return recent message history.

        Usage: ``/history [limit]``

        Default limit is 50 messages.
        """
        limit = 50
        if args:
            try:
                limit = int(args[0])
            except ValueError:
                return {"error": f"Invalid limit: {args[0]}. Must be a number."}
            if limit < 1:
                return {"error": "Limit must be at least 1"}

        history = self._chat.get_history(limit)
        return {
            "status": "ok",
            "history": history,
            "count": len(history),
        }

    # ------------------------------------------------------------------
    # Peer resolution  (can be overridden or set externally)
    # ------------------------------------------------------------------

    def _resolve_peer(self, name: str) -> str | None:
        """Resolve a peer display name to a peer ID.

        The base implementation returns ``None`` — subclasses or the
        ``AppController`` can set ``self.peer_map`` to a ``{name: id}``
        dict for real resolution.

        Args:
            name: Peer display name.

        Returns:
            The peer ID, or ``None`` if unknown.
        """
        mapping = getattr(self, "peer_map", None)
        if mapping and name in mapping:
            return mapping[name]
        return None