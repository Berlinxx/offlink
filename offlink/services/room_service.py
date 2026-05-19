"""Room management service — handle room creation/joining/leaving.

Provides the high-level ``RoomService`` class that orchestrates transport
(TCP) and discovery (mDNS) into a room-based lifecycle.  Supports two
roles:

* **HOTSPOT** — the peer that creates the room, starts TCP servers, and
  registers the service via mDNS.
* **CLIENT** — a peer that discovers a HOTSPOT via mDNS, connects to it,
  and becomes a room member.

Auto-reconnect is handled for the CLIENT role: if the connection to the
HOTSPOT drops, the service re-discovers and re-connects every 5 seconds.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
import uuid
from typing import Callable, Optional, Set

from offlink.models.enums import ConnState, PeerRole
from offlink.models.peer import Peer
from offlink.models.room import Room
from offlink.services.discovery import DNSDiscovery
from offlink.services.transport import TransportService

logger = logging.getLogger(__name__)


class RoomService:
    """Room management for peer-to-peer voice intercom.

    Creates, joins, and leaves rooms.  Tracks members and automatically
    reconnects when the connection to a HOTSPOT is lost.

    Usage::

        # Create a room (HOTSPOT)
        srv = RoomService("rider1")
        await srv.create_room("group-ride")

        # Join a room (CLIENT)
        cli = RoomService("rider2")
        await cli.join_room("group-ride")

        # Get members
        members = srv.get_members()

        # Leave
        await cli.leave_room()
    """

    def __init__(
        self,
        name: str,
        *,
        transport: Optional[TransportService] = None,
        discovery: Optional[DNSDiscovery] = None,
    ) -> None:
        """Initialise the room service.

        Args:
            name: Display name of this peer (e.g. ``"rider1"``).
            transport: Injected transport service.  A default
                ``TransportService`` is created when ``None``.
            discovery: Injected discovery service.  A default
                ``DNSDiscovery`` is created when ``None``.
        """
        self._name = name
        self._role: Optional[str] = None
        self._room: Room = Room()
        self._members: dict[str, Peer] = {}

        # Services (injectable for testing)
        self._transport = transport or TransportService()
        self._discovery = discovery or DNSDiscovery()

        # Connection tracking (CLIENT mode)
        self._self_peer_id: Optional[str] = None
        self._hotspot_host: Optional[str] = None
        self._hotspot_voice_port: int = 8888
        self._hotspot_chat_port: int = 8889

        # Reconnect machinery
        self._reconnect_task: Optional[asyncio.Task] = None
        self._shutdown = False
        self._connection_lost = asyncio.Event()

        # Peer name dedup counter
        self._name_counters: dict[str, int] = {}

        # Clean shutdown guard
        self._cleanup_done = False

        # Callbacks
        self.on_hotspot_disconnected: Optional[Callable[[], None]] = None
        """Called when the CLIENT loses connection to the HOTSPOT."""

        self.on_peer_removed: Optional[Callable[[str], None]] = None
        """Called when a peer is removed from the room. Args: ``(peer_id)``."""

        # Wire transport callbacks
        self._transport.on_peer_connected = self._on_peer_connected
        self._transport.on_peer_disconnected = self._on_peer_disconnected

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def name(self) -> str:
        """Return the current room name (empty string if not in a room)."""
        return self._room.name

    @property
    def is_connected(self) -> bool:
        """``True`` if currently in a room (as HOTSPOT or CLIENT)."""
        return self._role is not None

    @property
    def my_role(self) -> str:
        """Our role: ``"HOTSPOT"``, ``"CLIENT"``, or ``"NONE"``."""
        return self._role or "NONE"

    # ------------------------------------------------------------------
    # Room lifecycle
    # ------------------------------------------------------------------

    async def create_room(
        self,
        name: str,
        voice_port: int = 8888,
        chat_port: int = 8889,
    ) -> None:
        """Create a room and become the HOTSPOT.

        Starts the TCP transport server (voice + chat) and registers
        this peer via mDNS so that other peers can discover and join.

        Args:
            name: Room name.
            voice_port: Voice channel TCP port (default 8888).
            chat_port: Chat channel TCP port (default 8889).

        Raises:
            RuntimeError: If already in a room.
        """
        if self._role is not None:
            raise RuntimeError(
                f"Already in room '{self._room.name}' as {self._role}"
            )

        self._role = "HOTSPOT"
        self._room = Room(name=name)

        ip = DNSDiscovery.get_local_ip()
        logger.info("Creating room '%s' as HOTSPOT on %s", name, ip)

        await self._transport.start_server(ip, voice_port, chat_port)

        # Encode room name in the mDNS service name so join_room can match.
        discovery_name = f"{name}_{self._name}"
        await self._discovery.register(discovery_name, "HOTSPOT", voice_port, chat_port)

        self._start_reconnect()
        logger.info("Room '%s' created (HOTSPOT)", name)

    async def join_room(self, name: str) -> None:
        """Join an existing room as a CLIENT.

        Discovers the HOTSPOT peer via mDNS, then opens TCP connections
        to it.

        Args:
            name: Room name to join.

        Raises:
            RuntimeError: If already in a room.
            ConnectionError: If no HOTSPOT found for the room.
        """
        if self._role is not None:
            raise RuntimeError(
                f"Already in room '{self._room.name}' as {self._role}"
            )

        self._role = "CLIENT"
        self._room = Room(name=name)

        logger.info("Joining room '%s' as CLIENT", name)

        # Discover the HOTSPOT
        services = await self._discovery.discover(timeout=5)
        hotspot = self._find_hotspot(services, name)
        if hotspot is None:
            self._role = None
            raise ConnectionError(f"No HOTSPOT found for room '{name}'")

        # Resolve the host IP address
        host = await self._resolve_host(hotspot)
        voice_port = int(hotspot.get("voice_port", 8888))
        chat_port = int(hotspot.get("chat_port", 8889))

        self._hotspot_host = host
        self._hotspot_voice_port = voice_port
        self._hotspot_chat_port = chat_port

        # Create a peer entry for the hotspot server
        hotspot_peer = Peer(
            id=f"hotspot-{name}",
            name=name,
            ip=host,
            voice_port=voice_port,
            chat_port=chat_port,
            role=PeerRole.HOTSPOT,
            status=ConnState.ONLINE,
        )
        self._members[hotspot_peer.id] = hotspot_peer

        self._self_peer_id = str(uuid.uuid4())
        await self._transport.connect(
            host, voice_port, chat_port,
            peer_id=self._self_peer_id,
        )

        self._start_reconnect()
        logger.info(
            "Joined room '%s' as CLIENT (connected to %s)", name, host,
        )

    async def leave_room(self) -> None:
        """Leave the current room.

        Disconnects all peers, unregisters the mDNS service, and stops
        the reconnect loop.  Safe to call multiple times — subsequent
        calls are no-ops.
        """
        if self._role is None or self._cleanup_done:
            return
        self._cleanup_done = True

        self._shutdown = True

        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            try:
                await asyncio.wait_for(self._reconnect_task, timeout=3.0)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
            self._reconnect_task = None

        await self._transport.disconnect_all()

        # Unregister mDNS — use the currently held discovery instance
        await self._discovery.unregister()
        await self._discovery.close()

        self._members.clear()
        self._name_counters.clear()
        self._room = Room(name="")
        self._role = None
        self._self_peer_id = None
        self._hotspot_host = None
        self._connection_lost.clear()

        logger.info("Left room")

    # ------------------------------------------------------------------
    # Member queries
    # ------------------------------------------------------------------

    def get_members(self) -> list[Peer]:
        """Return all known members with their current connection status.

        Includes both ONLINE and OFFLINE peers.  The returned list is
        a snapshot; caller may inspect ``peer.status`` to filter.
        """
        return list(self._members.values())

    def get_peer(self, name: str) -> Optional[Peer]:
        """Find a member by their display name.

        Args:
            name: Peer name to search for (e.g. ``"rider2"``).

        Returns:
            The ``Peer`` object if found, ``None`` otherwise.
        """
        for peer in self._members.values():
            if peer.name == name:
                return peer
        return None

    # ------------------------------------------------------------------
    # Transport callbacks  (fire from asyncio event loop)
    # ------------------------------------------------------------------

    def _on_peer_connected(self, peer_id: str) -> None:
        """Handle a peer connecting via the transport layer.

        * HOTSPOT role: a remote peer completed both streams.
        * CLIENT role:  our own connection to the HOTSPOT is established.
        """
        if self._shutdown:
            return

        # --- CLIENT: our own connection completed ---
        if peer_id == self._self_peer_id:
            for peer in self._members.values():
                if peer.role == PeerRole.HOTSPOT:
                    peer.status = ConnState.ONLINE
                    peer.last_seen = time.time()
            logger.debug("Self connection established (CLIENT)")
            return

        # --- HOTSPOT: a new (or reconnected) client ---
        if peer_id in self._members:
            self._members[peer_id].status = ConnState.ONLINE
            self._members[peer_id].last_seen = time.time()
            logger.info("Peer reconnected: <%s>", peer_id)
            return

        # Brand new peer — deduplicate display name
        base_name = f"rider-{peer_id[:8]}"
        display_name = base_name
        if self._name_counters.get(base_name, 0) > 0:
            self._name_counters[base_name] += 1
            display_name = f"{base_name}-{self._name_counters[base_name]}"
        else:
            self._name_counters[base_name] = 1
        peer = Peer(
            id=peer_id,
            name=display_name,
            role=PeerRole.CLIENT,
            status=ConnState.ONLINE,
            last_seen=time.time(),
        )
        self._members[peer_id] = peer
        logger.info("Peer connected: <%s> %s", peer_id, display_name)

    def _on_peer_disconnected(self, peer_id: str) -> None:
        """Handle a peer disconnecting from the transport layer."""
        if self._shutdown or self._cleanup_done:
            return

        # --- CLIENT: our connection to the hotspot dropped ---
        if peer_id == self._self_peer_id:
            self._connection_lost.set()
            for peer in self._members.values():
                if peer.role == PeerRole.HOTSPOT:
                    peer.status = ConnState.OFFLINE
            logger.warning("Connection to hotspot lost")
            return

        # --- HOTSPOT: a remote peer disconnected ---
        if peer_id in self._members:
            self._members[peer_id].status = ConnState.OFFLINE
            logger.info("Peer disconnected: <%s>", peer_id)
            # If the disconnected peer is the hotspot (in CLIENT mode),
            # trigger disconnect notice for all remaining clients
            peer_rec = self._members[peer_id]
            if peer_rec.role == PeerRole.HOTSPOT and self._role == "CLIENT":
                logger.warning("Hotspot peer <%s> left — disconnecting all clients", peer_id)
                asyncio.create_task(self._notify_all_clients())

    # ------------------------------------------------------------------
    # Discovery helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _find_hotspot(
        services: list[dict],
        room_name: str,
    ) -> Optional[dict]:
        """Find a HOTSPOT service matching *room_name*.

        Scans the list returned by ``DNSDiscovery.discover()``.
        A service is considered matching when:

        * its ``role`` property equals ``"HOTSPOT"``, **and**
        * the service name contains ``"{room_name}_"``.

        Returns the service dict, or ``None``.
        """
        marker = f"{room_name}_"
        for svc in services:
            if svc.get("role") != "HOTSPOT":
                continue
            svc_name = svc.get("name", "")
            if marker in svc_name:
                return svc
        return None

    @staticmethod
    async def _resolve_host(info: dict) -> str:
        """Resolve the IP address of a discovered service.

        Uses ``getaddrinfo`` on the service's hostname.  Falls back
        to returning the cleaned hostname if resolution fails.
        """
        host = info.get("host", "")
        if not host:
            raise ConnectionError("No host in discovered service info")

        # Strip trailing dot from mDNS hostnames (e.g. ``rider1.local.``)
        host_clean = host[:-1] if host.endswith(".") else host

        loop = asyncio.get_running_loop()
        try:
            addrs = await loop.getaddrinfo(
                host_clean, 0, family=socket.AF_INET,
            )
            if addrs:
                return addrs[0][4][0]
        except OSError:
            logger.warning("getaddrinfo failed for %s", host_clean)

        return host_clean

    async def _notify_all_clients(self) -> None:
        """Gracefully disconnect all remaining clients after hotspot leaves."""
        self._shutdown = True
        for member_id, member in list(self._members.items()):
            if member.role == PeerRole.CLIENT:
                member.status = ConnState.OFFLINE
                logger.info("Client <%s> disconnected (hotspot left)", member_id)
        await self._transport.disconnect_all()
        self._cleanup_done = True

    # ------------------------------------------------------------------
    # Auto-reconnect  (CLIENT role only)
    # ------------------------------------------------------------------

    def _start_reconnect(self) -> None:
        """Start the background reconnect loop.

        The loop runs as a daemon-style asyncio task and is cancelled
        when ``leave_room()`` is called.
        """
        self._shutdown = False
        self._connection_lost.clear()
        if self._reconnect_task is not None and not self._reconnect_task.done():
            self._reconnect_task.cancel()
        self._reconnect_task = asyncio.create_task(self._reconnect_loop())
        logger.debug("Reconnect loop started")

    async def _reconnect_loop(self) -> None:
        """Background loop: every 5 s, try to reconnect if connection lost.

        Only active in CLIENT mode.  When :attr:`_connection_lost` is
        set, :meth:`_try_reconnect_client` is called to re-discover and
        re-connect to the HOTSPOT.
        """
        while not self._shutdown:
            try:
                await asyncio.sleep(5)

                if self._role == "CLIENT" and self._connection_lost.is_set():
                    await self._try_reconnect_client()

            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("Unhandled error in reconnect loop")

    async def _try_reconnect_client(self) -> None:
        """Attempt to re-establish the connection to the HOTSPOT.

        1. Re-discover the HOTSPOT via mDNS.
        2. Re-resolve the host address.
        3. Re-connect the transport.

        On success the transport's ``on_peer_connected`` callback will
        restore the peer state.
        """
        logger.info("Attempting reconnection to hotspot...")

        try:
            services = await self._discovery.discover(timeout=5)
            hotspot = self._find_hotspot(services, self._room.name)
            if hotspot is None:
                logger.warning(
                    "Hotspot not found during reconnect, will retry",
                )
                return

            host = await self._resolve_host(hotspot)
            voice_port = int(
                hotspot.get("voice_port", self._hotspot_voice_port),
            )
            chat_port = int(
                hotspot.get("chat_port", self._hotspot_chat_port),
            )

            self._self_peer_id = str(uuid.uuid4())
            await self._transport.connect(
                host, voice_port, chat_port,
                peer_id=self._self_peer_id,
            )
            self._hotspot_host = host
            self._connection_lost.clear()

            logger.info("Reconnected to hotspot at %s", host)

        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Reconnect attempt failed: %s", e)
