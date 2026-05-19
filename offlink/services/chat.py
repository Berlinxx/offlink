"""Chat message service — send/receive text between peers."""

import time
from typing import Callable, Optional

from offlink.models.enums import MsgType
from offlink.models.message import Message


class ChatService:
    """High-level chat service for peer-to-peer text messaging.

    Manages message history, offline queuing, and provides an async
    API for sending / broadcasting text messages via an injected
    transport layer.

    Usage::

        chat = ChatService()
        chat.transport = my_transport  # must expose send_chat & broadcast_chat
        chat.on_message = my_callback
        await chat.send_message("peer-uuid", "Hello!")
    """

    def __init__(self) -> None:
        # Internal message storage – newest last, newest first on get_history.
        self._history: list[dict] = []

        # Offline message queue: peer_id -> list of dicts
        self._offline_queue: dict[str, list[dict]] = {}

        # Transport layer (set externally).  Expected interface:
        #   async send_chat(peer_id: str, data: bytes) -> None
        #   async broadcast_chat(data: bytes) -> None
        self.transport: Optional[object] = None

        # Callback invoked when a new message arrives.
        # Signature: ``callable(message: dict) -> None``
        self.on_message: Optional[Callable[[dict], None]] = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def send_message(self, peer_id: str, text: str) -> None:
        """Send a text message to a specific peer.

        Creates a Message (type TEXT), persists it to history, and
        delegates the actual network send to ``self.transport.send_chat``.

        Args:
            peer_id:  The recipient peer ID.
            text:     Message body.
        """
        msg = Message(
            type=MsgType.TEXT,
            sender_id="",  # filled by transport if needed
            content=text,
        )
        self._append(msg)

        if self.transport is not None:
            await self.transport.send_chat(peer_id, msg.to_dict())

    async def broadcast(self, text: str) -> None:
        """Broadcast a text message to every connected peer.

        Args:
            text: Message body.
        """
        msg = Message(
            type=MsgType.TEXT,
            sender_id="",
            content=text,
        )
        self._append(msg)

        if self.transport is not None:
            await self.transport.broadcast_chat(msg.to_dict())

    def receive_message(self, peer_id: str, text: str) -> dict:
        """Handle an incoming text message from the transport layer.

        Creates a Message with the remote peer as sender, stores it in
        history, triggers the ``on_message`` callback, and returns the
        message dict.

        Args:
            peer_id:  Sender peer ID.
            text:     Message content.

        Returns:
            The newly created message as a dict.
        """
        msg = Message(
            type=MsgType.TEXT,
            sender_id=peer_id,
            content=text,
        )
        self._append(msg)

        if self.on_message is not None:
            self.on_message(msg.to_dict())

        return msg.to_dict()

    def get_history(self, limit: int = 50) -> list[dict]:
        """Return the most recent messages, newest-first.

        Args:
            limit: Maximum number of messages to return (default 50).

        Returns:
            List of message dicts in reverse chronological order.
        """
        return list(reversed(self._history[-limit:]))

    def clear_history(self) -> None:
        """Clear all in-memory message history."""
        self._history.clear()

    # ------------------------------------------------------------------
    # Offline queue
    # ------------------------------------------------------------------

    def store_offline(self, peer_id: str, msg: dict) -> None:
        """Queue a message for a peer that is currently offline.

        Args:
            peer_id:  Target peer ID.
            msg:      Message dict (as returned by ``Message.to_dict()``).
        """
        self._offline_queue.setdefault(peer_id, []).append(msg)

    async def flush_offline(self, peer_id: str) -> list[dict]:
        """Send all queued offline messages to a peer that just reconnected.

        Each queued message is sent via ``self.transport.send_chat``.
        The queue is cleared afterwards.

        Args:
            peer_id:  The reconnected peer ID.

        Returns:
            The list of messages that were flushed (now empty in the queue).
        """
        queued = self._offline_queue.pop(peer_id, [])
        if self.transport is not None:
            for msg in queued:
                await self.transport.send_chat(peer_id, msg)
        return queued

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _append(self, msg: Message) -> None:
        """Convert a Message to a dict and append to history."""
        self._history.append({
            "id": msg.id,
            "type": msg.type.value,
            "sender_id": msg.sender_id,
            "content": msg.content,
            "timestamp": msg.timestamp,
        })
