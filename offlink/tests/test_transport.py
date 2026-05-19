"""Tests for offlink.services.transport — async TCP multi-peer transport."""

import asyncio
import uuid
import pytest
from offlink.services.transport import TransportService
from offlink.services.protocol import (
    FRAME_TYPE_VOICE,
    FRAME_TYPE_CHAT,
    encode_frame,
    read_frame,
)


@pytest.fixture
async def transport_pair():
    """Create a server transport + connect a client.

    Yields (server, client, client_peer_id, callbacks) with
    the server already started and the client connected.

    callbacks is a dict with keys:
      server_connected, server_disconnected,
      server_voice, server_chat,
      client_connected, client_disconnected,
      client_voice, client_chat

    Each is a list that callbacks append to.
    """
    server = TransportService()
    client = TransportService()

    callbacks = {
        "server_connected": [],
        "server_disconnected": [],
        "server_voice": [],
        "server_chat": [],
        "client_connected": [],
        "client_disconnected": [],
        "client_voice": [],
        "client_chat": [],
    }

    server.on_peer_connected = lambda pid: callbacks["server_connected"].append(pid)
    server.on_peer_disconnected = lambda pid: callbacks["server_disconnected"].append(pid)
    server.on_voice_frame = lambda pid, frame: callbacks["server_voice"].append((pid, frame))
    server.on_chat_frame = lambda pid, payload: callbacks["server_chat"].append((pid, payload))

    client.on_peer_connected = lambda pid: callbacks["client_connected"].append(pid)
    client.on_peer_disconnected = lambda pid: callbacks["client_disconnected"].append(pid)
    client.on_voice_frame = lambda pid, frame: callbacks["client_voice"].append((pid, frame))
    client.on_chat_frame = lambda pid, payload: callbacks["client_chat"].append((pid, payload))

    await server.start_server("127.0.0.1", 0, 0)
    voice_port = server._voice_server.sockets[0].getsockname()[1]
    chat_port = server._chat_server.sockets[0].getsockname()[1]

    client_peer_id = str(uuid.uuid4())
    await client.connect("127.0.0.1", voice_port, chat_port, peer_id=client_peer_id)

    # Give callbacks time to fire
    await asyncio.sleep(0.05)

    yield server, client, client_peer_id, callbacks

    # Cleanup
    await client.disconnect_all()
    await server.disconnect_all()


class TestServerLifecycle:
    """start_server() and disconnect_all()."""

    @pytest.mark.asyncio
    async def test_start_server_binds_ports(self):
        """start_server() creates two listening TCP servers."""
        svc = TransportService()
        await svc.start_server("127.0.0.1", 0, 0)
        assert svc._voice_server is not None
        assert svc._chat_server is not None
        await svc.disconnect_all()

    @pytest.mark.asyncio
    async def test_disconnect_all_cleans_up(self):
        """disconnect_all() stops servers and clears peers."""
        svc = TransportService()
        await svc.start_server("127.0.0.1", 0, 0)
        await svc.disconnect_all()
        assert svc._voice_server is None
        assert svc._chat_server is None
        assert len(svc._peers) == 0


class TestConnectAndCallbacks:
    """Client connect and peer lifecycle callbacks."""

    @pytest.mark.asyncio
    async def test_connect_single_peer(self, transport_pair):
        """Single client connect triggers on_peer_connected."""
        server, _, client_peer_id, callbacks = transport_pair
        assert client_peer_id in callbacks["server_connected"]

    @pytest.mark.asyncio
    async def test_multiple_clients(self):
        """Multiple clients can connect and all fire on_peer_connected."""
        server = TransportService()
        clients = []
        connected = []
        server.on_peer_connected = lambda pid: connected.append(pid)

        await server.start_server("127.0.0.1", 0, 0)
        voice_port = server._voice_server.sockets[0].getsockname()[1]
        chat_port = server._chat_server.sockets[0].getsockname()[1]

        for _ in range(3):
            c = TransportService()
            peer_id = str(uuid.uuid4())
            await c.connect("127.0.0.1", voice_port, chat_port, peer_id=peer_id)
            clients.append(c)

        await asyncio.sleep(0.05)
        assert len(connected) == 3
        assert len(server._peers) == 3

        for c in clients:
            await c.disconnect_all()
        await server.disconnect_all()

    @pytest.mark.asyncio
    async def test_on_peer_disconnected(self):
        """Disconnecting a client fires on_peer_disconnected."""
        server = TransportService()
        disconnected = []
        server.on_peer_disconnected = lambda pid: disconnected.append(pid)

        await server.start_server("127.0.0.1", 0, 0)
        voice_port = server._voice_server.sockets[0].getsockname()[1]
        chat_port = server._chat_server.sockets[0].getsockname()[1]

        client = TransportService()
        peer_id = str(uuid.uuid4())
        await client.connect("127.0.0.1", voice_port, chat_port, peer_id=peer_id)
        await asyncio.sleep(0.05)

        await client.disconnect(peer_id)
        await asyncio.sleep(0.05)

        # Server should fire on_peer_disconnected when stream lost
        # (client disconnect causes server stream to drop)
        assert len(disconnected) >= 1
        await server.disconnect_all()


class TestBroadcast:
    """broadcast_voice() and broadcast_chat()."""

    @pytest.mark.asyncio
    async def test_broadcast_voice_to_all(self, transport_pair):
        """Broadcast voice sends to all connected peers."""
        server, client, _, callbacks = transport_pair
        frame = b"\x00" * 100

        await server.broadcast_voice(frame)
        await asyncio.sleep(0.05)

        # Client received the voice frame (client.on_voice_frame fires)
        assert len(callbacks["client_voice"]) >= 1

    @pytest.mark.asyncio
    async def test_broadcast_chat_to_all(self, transport_pair):
        """Broadcast chat sends to all connected peers."""
        server, client, _, callbacks = transport_pair
        payload = b'{"msg": "hello"}'

        await server.broadcast_chat(payload)
        await asyncio.sleep(0.05)

        assert len(callbacks["client_chat"]) >= 1
        assert callbacks["client_chat"][0][1] == payload

    @pytest.mark.asyncio
    async def test_broadcast_voice_with_exclude(self, transport_pair):
        """Excluded peer does not receive the voice frame."""
        server, client, client_peer_id, callbacks = transport_pair
        frame = b"\x01" * 100

        await server.broadcast_voice(frame, exclude={client_peer_id})
        await asyncio.sleep(0.05)

        # The client was excluded — no new frames
        assert len(callbacks["client_voice"]) == 0


class TestDisconnect:
    """disconnect() and stream cleanup."""

    @pytest.mark.asyncio
    async def test_disconnect_cleans_up(self, transport_pair):
        """disconnect() removes peer."""
        server, client, client_peer_id, _callbacks = transport_pair
        assert client_peer_id in server._peers

        await client.disconnect(client_peer_id)
        await asyncio.sleep(0.05)

        # Peer removed from client's list
        assert client_peer_id not in client._peers

    @pytest.mark.asyncio
    async def test_disconnect_idempotent(self, transport_pair):
        """Calling disconnect() twice on the same peer doesn't crash."""
        _server, client, client_peer_id, _callbacks = transport_pair
        await client.disconnect(client_peer_id)
        await client.disconnect(client_peer_id)  # second call is no-op

    @pytest.mark.asyncio
    async def test_reconnect_same_peer_id(self):
        """Connecting with same peer_id works after disconnect."""
        server = TransportService()
        connected = []
        disconnected = []
        server.on_peer_connected = lambda pid: connected.append(pid)
        server.on_peer_disconnected = lambda pid: disconnected.append(pid)

        await server.start_server("127.0.0.1", 0, 0)
        voice_port = server._voice_server.sockets[0].getsockname()[1]
        chat_port = server._chat_server.sockets[0].getsockname()[1]

        peer_id = str(uuid.uuid4())
        client = TransportService()

        # Connect, disconnect, reconnect
        await client.connect("127.0.0.1", voice_port, chat_port, peer_id=peer_id)
        await asyncio.sleep(0.05)
        await client.disconnect(peer_id)
        await asyncio.sleep(0.1)

        # Reconnect with same peer_id
        await client.connect("127.0.0.1", voice_port, chat_port, peer_id=peer_id)
        await asyncio.sleep(0.05)

        assert peer_id in server._peers
        await client.disconnect_all()
        await server.disconnect_all()


class TestPeerProperty:
    """peer_count property."""

    @pytest.mark.asyncio
    async def test_peer_count(self, transport_pair):
        """_peers dict reflects connected peers."""
        server, client, client_peer_id, _callbacks = transport_pair
        assert len(server._peers) == 1
        assert client_peer_id in server._peers


class TestSendChat:
    """send_chat() — unicast to specific peer."""

    @pytest.mark.asyncio
    async def test_send_chat_to_server(self):
        """Client can send chat to server (unicast)."""
        server = TransportService()
        chat_frames = []
        server.on_chat_frame = lambda pid, payload: chat_frames.append((pid, payload))

        await server.start_server("127.0.0.1", 0, 0)
        voice_port = server._voice_server.sockets[0].getsockname()[1]
        chat_port = server._chat_server.sockets[0].getsockname()[1]

        client = TransportService()
        peer_id = str(uuid.uuid4())
        await client.connect("127.0.0.1", voice_port, chat_port, peer_id=peer_id)
        await asyncio.sleep(0.05)

        # Client sends chat TO the server (server.on_chat_frame fires)
        payload = b"test unicast"
        await client.send_chat(peer_id, payload)
        await asyncio.sleep(0.05)

        assert len(chat_frames) >= 1
        await client.disconnect_all()
        await server.disconnect_all()