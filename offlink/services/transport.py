"""Async TCP multi-peer transport for star topology.

Each peer connection consists of two separate TCP streams (voice + chat).
The service supports both server (hub) and client (node) roles, with
automatic peer lifecycle management, keepalive, and callback dispatch.
"""

import asyncio
import logging
import random
import socket
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Optional

from offlink.services.protocol import (
    FRAME_TYPE_VOICE,
    FRAME_TYPE_CHAT,
    FRAME_TYPE_PING,
    FRAME_TYPE_PONG,
    FRAME_TYPE_ACK,
    read_frame,
    send_frame,
    ProtocolError,
)

logger = logging.getLogger(__name__)


@dataclass
class PeerConnection:
    """Two-stream connection to a single peer.

    Attributes:
        peer_id: Unique identifier for this peer.
        voice_reader: StreamReader for the voice TCP connection.
        voice_writer: StreamWriter for the voice TCP connection.
        chat_reader: StreamReader for the chat TCP connection.
        chat_writer: StreamWriter for the chat TCP connection.
        connected_at: Unix timestamp when the peer fully connected.
    """
    peer_id: str
    voice_reader: asyncio.StreamReader
    voice_writer: asyncio.StreamWriter
    chat_reader: asyncio.StreamReader
    chat_writer: asyncio.StreamWriter
    connected_at: float = field(default_factory=time.time)


class TransportService:
    """Async TCP multi-peer transport for star topology.

    Manages multiple peer connections, each consisting of two separate TCP
    streams (voice + chat). Provides broadcast and unicast messaging with
    lifecycle callbacks.

    Callbacks (set before starting/connecting):
        on_peer_connected(peer_id: str) — fired when both streams established.
        on_peer_disconnected(peer_id: str) — fired when peer fully removed.
        on_voice_frame(peer_id: str, frame: bytes) — voice data received.
        on_chat_frame(peer_id: str, payload: bytes) — chat data received.
    """

    def __init__(self) -> None:
        self._peers: dict[str, PeerConnection] = {}
        self._voice_server: Optional[asyncio.Server] = None
        self._chat_server: Optional[asyncio.Server] = None
        self._keepalive_task: Optional[asyncio.Task] = None

        self._pending: dict[str, dict[str, tuple]] = {}
        self._last_pong: dict[str, float] = {}
        self.on_peer_connected: Optional[Callable[[str], None]] = None
        self.on_peer_disconnected: Optional[Callable[[str], None]] = None
        self.on_voice_frame: Optional[Callable[[str, bytes], None]] = None
        self.on_chat_frame: Optional[Callable[[str, bytes], None]] = None

    # ── Lifecycle ────────────────────────────────────────────────

    async def start_server(
        self, host: str, voice_port: int, chat_port: int
    ) -> None:
        """Start voice and chat TCP servers.

        Both servers run concurrently on the given host and ports.
        Each accepted connection is identified via an initial
        FRAME_TYPE_ACK containing the peer's ID.

        Args:
            host: Bind address (e.g. '0.0.0.0' or '127.0.0.1').
            voice_port: TCP port for voice connections.
            chat_port: TCP port for chat connections.
        """
        self._voice_server = await asyncio.start_server(
            self._on_voice_connect, host=host, port=voice_port
        )
        self._chat_server = await asyncio.start_server(
            self._on_chat_connect, host=host, port=chat_port
        )
        logger.info(
            "Transport servers listening on %s:%d (voice) and %s:%d (chat)",
            host, voice_port, host, chat_port,
        )
        self._start_keepalive()

    async def connect(
        self,
        host: str,
        voice_port: int,
        chat_port: int,
        peer_id: Optional[str] = None,
    ) -> str:
        """Connect to a remote transport server as a client.

        Opens two TCP connections (voice + chat), identifies this peer
        by sending a FRAME_TYPE_ACK with the peer_id on each stream,
        and registers the peer locally.

        Args:
            host: Remote server hostname or IP.
            voice_port: Remote voice port.
            chat_port: Remote chat port.
            peer_id: Optional explicit peer ID. Auto-generated if omitted.

        Returns:
            The peer_id assigned to this connection.
        """
        if peer_id is None:
            peer_id = str(uuid.uuid4())

        voice_reader, voice_writer = await asyncio.open_connection(
            host, voice_port
        )
        self._set_nodelay(voice_writer)

        try:
            chat_reader, chat_writer = await asyncio.open_connection(
                host, chat_port
            )
            self._set_nodelay(chat_writer)
        except Exception:
            voice_writer.close()
            raise

        identify_payload = peer_id.encode("utf-8")
        await send_frame(voice_writer, FRAME_TYPE_ACK, identify_payload)
        await send_frame(chat_writer, FRAME_TYPE_ACK, identify_payload)

        conn = PeerConnection(
            peer_id=peer_id,
            voice_reader=voice_reader,
            voice_writer=voice_writer,
            chat_reader=chat_reader,
            chat_writer=chat_writer,
        )
        self._peers[peer_id] = conn
        self._last_pong[peer_id] = time.time()

        # Start background reader loops
        asyncio.create_task(self._read_voice_loop(peer_id))
        asyncio.create_task(self._read_chat_loop(peer_id))

        logger.info(
            "Connected to %s:%d/%d as peer <%s>",
            host, voice_port, chat_port, peer_id,
        )
        self._fire(self.on_peer_connected, peer_id)
        return peer_id

    async def disconnect(self, peer_id: str) -> None:
        """Disconnect a specific peer and clean up both streams.

        Args:
            peer_id: The peer to disconnect.
        """
        conn = self._peers.pop(peer_id, None)
        self._pending.pop(peer_id, None)
        self._last_pong.pop(peer_id, None)
        if conn is None:
            return
        self._close_writer(conn.voice_writer)
        self._close_writer(conn.chat_writer)
        logger.info("Disconnected peer <%s>", peer_id)
        self._fire(self.on_peer_disconnected, peer_id)

    async def disconnect_all(self) -> None:
        """Disconnect all peers and stop both servers."""
        for peer_id in list(self._peers.keys()):
            await self.disconnect(peer_id)

        if self._keepalive_task is not None:
            self._keepalive_task.cancel()
            self._keepalive_task = None

        for server in (self._voice_server, self._chat_server):
            if server is not None:
                server.close()
                await server.wait_closed()

        self._voice_server = None
        self._chat_server = None
        logger.info("All peers disconnected and servers stopped")

    # ── Messaging ────────────────────────────────────────────────

    async def broadcast_voice(
        self, frame: bytes, exclude: Optional[set[str]] = None
    ) -> None:
        """Send a voice frame to all connected peers.

        Args:
            frame: Raw voice frame payload (e.g. Opus-encoded audio).
            exclude: Optional set of peer_ids to skip.
        """
        if exclude is None:
            exclude = set()
        for peer_id, conn in list(self._peers.items()):
            if peer_id in exclude:
                continue
            try:
                await send_frame(conn.voice_writer, FRAME_TYPE_VOICE, frame)
            except (ConnectionError, BrokenPipeError, OSError):
                logger.warning("Broadcast voice failed to peer <%s>", peer_id)
                await self._on_stream_lost(peer_id, "voice")

    async def broadcast_chat(
        self, payload: bytes, exclude: Optional[set[str]] = None
    ) -> None:
        """Send a chat payload to all connected peers.

        Args:
            payload: Chat message bytes (typically JSON-encoded).
            exclude: Optional set of peer_ids to skip.
        """
        if exclude is None:
            exclude = set()
        for peer_id, conn in list(self._peers.items()):
            if peer_id in exclude:
                continue
            try:
                await send_frame(conn.chat_writer, FRAME_TYPE_CHAT, payload)
            except (ConnectionError, BrokenPipeError, OSError):
                logger.warning("Broadcast chat failed to peer <%s>", peer_id)
                await self._on_stream_lost(peer_id, "chat")

    async def send_chat(self, peer_id: str, payload: bytes) -> None:
        """Send a chat payload to a specific peer.

        Args:
            peer_id: Target peer identifier.
            payload: Chat message bytes.

        Raises:
            KeyError: If peer_id is not connected.
        """
        conn = self._peers[peer_id]
        try:
            await send_frame(conn.chat_writer, FRAME_TYPE_CHAT, payload)
        except (ConnectionError, BrokenPipeError, OSError):
            logger.warning("Send chat failed to peer <%s>", peer_id)
            await self._on_stream_lost(peer_id, "chat")
            raise

    # ── Server connection handlers ───────────────────────────────

    async def _on_voice_connect(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Handle an incoming voice connection."""
        self._set_nodelay(writer)
        peer_id = await self._read_identify(reader, writer)
        if peer_id is None:
            return

        if peer_id in self._pending and "voice" in self._pending[peer_id]:
            logger.warning("Duplicate voice connection for peer <%s>", peer_id)
            self._close_writer(writer)
            return

        if peer_id not in self._pending:
            self._pending[peer_id] = {}
        self._pending[peer_id]["voice"] = (reader, writer)
        logger.debug("Voice stream received for peer <%s>", peer_id)

        await self._try_complete_peer(peer_id)

    async def _on_chat_connect(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Handle an incoming chat connection."""
        self._set_nodelay(writer)
        peer_id = await self._read_identify(reader, writer)
        if peer_id is None:
            return

        if peer_id in self._pending and "chat" in self._pending[peer_id]:
            logger.warning("Duplicate chat connection for peer <%s>", peer_id)
            self._close_writer(writer)
            return

        if peer_id not in self._pending:
            self._pending[peer_id] = {}
        self._pending[peer_id]["chat"] = (reader, writer)
        logger.debug("Chat stream received for peer <%s>", peer_id)

        await self._try_complete_peer(peer_id)

    async def _read_identify(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> Optional[str]:
        """Read the initial identity frame from a new connection.

        Expects a FRAME_TYPE_ACK with the peer_id as UTF-8 payload.

        Returns:
            Peer ID string, or None if identification failed.
        """
        try:
            frame_type, payload = await read_frame(reader)
        except (ConnectionError, BrokenPipeError, asyncio.IncompleteReadError):
            logger.debug("Client disconnected before sending identity")
            self._close_writer(writer)
            return None
        except Exception:
            logger.exception("Error reading identity frame")
            self._close_writer(writer)
            return None

        if frame_type != FRAME_TYPE_ACK:
            logger.warning(
                "Expected ACK frame for identification, got %d", frame_type
            )
            self._close_writer(writer)
            return None

        try:
            peer_id = payload.decode("utf-8")
        except UnicodeDecodeError:
            logger.warning("Invalid UTF-8 in identity payload")
            self._close_writer(writer)
            return None

        if not peer_id:
            logger.warning("Empty peer_id in identity frame")
            self._close_writer(writer)
            return None

        return peer_id

    async def _try_complete_peer(self, peer_id: str) -> None:
        """If both voice and chat streams exist, create the PeerConnection."""
        pending = self._pending.get(peer_id)
        if pending is None:
            return
        if "voice" not in pending or "chat" not in pending:
            return

        voice_reader, voice_writer = pending["voice"]
        chat_reader, chat_writer = pending["chat"]

        conn = PeerConnection(
            peer_id=peer_id,
            voice_reader=voice_reader,
            voice_writer=voice_writer,
            chat_reader=chat_reader,
            chat_writer=chat_writer,
        )
        self._peers[peer_id] = conn
        self._last_pong[peer_id] = time.time()
        del self._pending[peer_id]

        # Start background reader loops
        asyncio.create_task(self._read_voice_loop(peer_id))
        asyncio.create_task(self._read_chat_loop(peer_id))

        logger.info("Peer fully connected: <%s>", peer_id)
        self._fire(self.on_peer_connected, peer_id)

    # ── Background reader loops ──────────────────────────────────

    async def _read_voice_loop(self, peer_id: str) -> None:
        """Background task: read frames from a peer's voice stream."""
        conn = self._peers.get(peer_id)
        if conn is None:
            return
        reader = conn.voice_reader
        try:
            while True:
                frame_type, payload = await read_frame(reader)
                if frame_type == FRAME_TYPE_VOICE:
                    self._fire(self.on_voice_frame, peer_id, payload)
                elif frame_type == FRAME_TYPE_PING:
                    await self._send_pong(conn.voice_writer)
                elif frame_type == FRAME_TYPE_PONG:
                    self._last_pong[peer_id] = time.time()
                # FRAME_TYPE_ACK and FRAME_TYPE_CHAT are unexpected
                # on the voice stream; they are silently ignored.
        except (ConnectionError, BrokenPipeError, asyncio.IncompleteReadError):
            logger.debug("Voice stream closed for peer <%s>", peer_id)
        except Exception:
            logger.exception("Voice read error for peer <%s>", peer_id)
        finally:
            await self._on_stream_lost(peer_id, "voice")

    async def _read_chat_loop(self, peer_id: str) -> None:
        """Background task: read frames from a peer's chat stream."""
        conn = self._peers.get(peer_id)
        if conn is None:
            return
        reader = conn.chat_reader
        try:
            while True:
                frame_type, payload = await read_frame(reader)
                if frame_type == FRAME_TYPE_CHAT:
                    self._fire(self.on_chat_frame, peer_id, payload)
                elif frame_type == FRAME_TYPE_PING:
                    await self._send_pong(conn.chat_writer)
                elif frame_type == FRAME_TYPE_PONG:
                    self._last_pong[peer_id] = time.time()
                # FRAME_TYPE_ACK and FRAME_TYPE_VOICE are unexpected
                # on the chat stream; they are silently ignored.
        except (ConnectionError, BrokenPipeError, asyncio.IncompleteReadError):
            logger.debug("Chat stream closed for peer <%s>", peer_id)
        except Exception:
            logger.exception("Chat read error for peer <%s>", peer_id)
        finally:
            await self._on_stream_lost(peer_id, "chat")

    # ── Stream lifecycle ─────────────────────────────────────────

    async def _on_stream_lost(self, peer_id: str, stream_type: str) -> None:
        """Handle a lost stream. Removes the peer entirely.

        When either the voice or chat stream of a peer is lost, the
        entire peer is disconnected and both streams are cleaned up.

        Args:
            peer_id: The peer whose stream was lost.
            stream_type: Description of what was lost ("voice", "chat",
                         or "keepalive").
        """
        if peer_id not in self._peers:
            return
        conn = self._peers.pop(peer_id, None)
        self._pending.pop(peer_id, None)
        self._last_pong.pop(peer_id, None)
        if conn is None:
            return
        self._close_writer(conn.voice_writer)
        self._close_writer(conn.chat_writer)
        logger.info(
            "Peer <%s> disconnected (%s stream lost)", peer_id, stream_type
        )
        self._fire(self.on_peer_disconnected, peer_id)

    # ── Keepalive (ping/pong) ────────────────────────────────────

    def _start_keepalive(self) -> None:
        """Start the periodic keepalive task if not already running."""
        if self._keepalive_task is not None:
            return
        self._keepalive_task = asyncio.create_task(self._keepalive_loop())

    async def _keepalive_loop(self) -> None:
        """Send PING to all peers every 5 seconds.

        Peers that don't respond with a PONG within 15 seconds are
        disconnected.
        """
        while True:
            await asyncio.sleep(5)
            now = time.time()
            for peer_id, conn in list(self._peers.items()):
                try:
                    await send_frame(conn.voice_writer, FRAME_TYPE_PING, b"")
                except (ConnectionError, BrokenPipeError, OSError):
                    logger.debug("Keepalive PING failed to peer <%s>", peer_id)
                    asyncio.create_task(
                        self._on_stream_lost(peer_id, "keepalive")
                    )
                    continue

                last = self._last_pong.get(peer_id, 0)
                if now - last > 15:
                    logger.warning(
                        "Peer <%s> unresponsive (no PONG in %.0fs)",
                        peer_id, now - last,
                    )
                    asyncio.create_task(
                        self._on_stream_lost(peer_id, "keepalive")
                    )

    # ── Helpers ──────────────────────────────────────────────────

    @staticmethod
    def _set_nodelay(writer: asyncio.StreamWriter) -> None:
        """Enable TCP_NODELAY on the underlying socket.

        Disables Nagle's algorithm to reduce latency for real-time
        voice and chat frames.
        """
        sock = writer.get_extra_info("socket")
        if sock is not None and hasattr(sock, "fileno") and sock.fileno() != -1:
            try:
                sock.setsockopt(
                    socket.IPPROTO_TCP, socket.TCP_NODELAY, 1
                )
            except OSError:
                pass

    @staticmethod
    def _close_writer(writer: asyncio.StreamWriter) -> None:
        """Close a stream writer, ignoring any errors."""
        try:
            writer.close()
        except Exception:
            pass

    @staticmethod
    async def _send_pong(writer: asyncio.StreamWriter) -> None:
        """Send a PONG frame, ignoring errors."""
        try:
            await send_frame(writer, FRAME_TYPE_PONG, b"")
        except Exception:
            pass

    @staticmethod
    def _fire(
        callback: Optional[Callable[..., None]], *args: object
    ) -> None:
        """Invoke a callback if it is set.

        Catches and logs any exception raised by the callback to
        prevent it from crashing background tasks.
        """
        if callback is not None:
            try:
                callback(*args)
            except Exception:
                logger.exception(
                    "Callback %s raised an error", getattr(callback, "__name__", repr(callback))
                )
