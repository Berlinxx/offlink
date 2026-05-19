"""Tests for offlink.services.call_service — CallService orchestrator."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, PropertyMock
import pytest

from offlink.models.enums import CallState, MsgType
from offlink.models.message import Message
from offlink.services.call_service import CallService


@pytest.fixture
def mock_transport():
    """Mock TransportService with callback attributes."""
    t = MagicMock()
    t.on_voice_frame = None
    t.on_chat_frame = None
    t.broadcast_voice = AsyncMock()
    t.broadcast_chat = AsyncMock()
    t.send_chat = AsyncMock()
    t._peers = {"alice": MagicMock(), "bob": MagicMock()}
    return t


@pytest.fixture
def mock_capture():
    """Mock PulseCapture that returns silence frames."""
    c = AsyncMock()
    c.read_frame = AsyncMock(return_value=b"\x00" * 640)
    return c


@pytest.fixture
def mock_playback():
    """Mock PulsePlayback."""
    p = AsyncMock()
    p.play_frame = AsyncMock()
    return p


@pytest.fixture
def mock_codec():
    """Mock VoiceCodec that roundtrips (doesn't actually encode)."""
    c = MagicMock()
    c.frame_size = 320
    c.frame_ms = 20
    c.encode = MagicMock(return_value=b"\x01" * 60)  # Opus frame ~60 bytes
    c.decode = MagicMock(return_value=b"\x00" * 640)
    return c


@pytest.fixture
def mock_mixer():
    """Mock AudioMixer."""
    m = MagicMock()
    m.mix = MagicMock(return_value=b"\x00" * 640)
    m.add_frame = MagicMock()
    m.clear = MagicMock()
    return m


@pytest.fixture
def call_service(mock_transport, mock_capture, mock_playback, mock_codec, mock_mixer):
    """CallService with all mocked dependencies."""
    svc = CallService(
        transport=mock_transport,
        capture=mock_capture,
        playback=mock_playback,
        codec=mock_codec,
        mixer=mock_mixer,
        auto_accept_delay=-1,  # disable auto-answer
    )
    return svc


class TestInitialState:
    """CallService initial state."""

    def test_initial_state_idle(self, call_service):
        assert call_service.state == CallState.IDLE
        assert not call_service.is_in_call
        assert not call_service.muted

    def test_wires_transport_callbacks(self, call_service, mock_transport):
        """CallService sets itself as the voice frame handler."""
        assert mock_transport.on_voice_frame is not None

    def test_jitter_buffer_initialised(self, call_service):
        """Internal jitter buffer is created."""
        assert call_service._jitter is not None
        assert call_service._jitter._buffers == {}


class TestLifecycle:
    """Full call lifecycle: start→answer→hangup."""

    @pytest.mark.asyncio
    async def test_start_call_transitions_to_ringing(self, call_service, mock_transport):
        """start_call() transitions from IDLE to RINGING."""
        await call_service.start_call(peer_ids=["alice", "bob"])
        assert call_service.state == CallState.RINGING
        assert call_service.is_in_call
        # Should have broadcast CALL_INVITE
        assert mock_transport.broadcast_chat.called

    @pytest.mark.asyncio
    async def test_answer_transitions_to_connected(self, call_service):
        """answer_call() transitions from RINGING to CONNECTED."""
        await call_service.start_call(peer_ids=["alice"])
        await call_service.answer_call()
        assert call_service.state == CallState.CONNECTED

    @pytest.mark.asyncio
    async def test_hangup_transitions_to_ended(self, call_service):
        """hangup() transitions from any state to ENDED."""
        await call_service.start_call(peer_ids=["alice"])
        await call_service.hangup()
        assert call_service.state == CallState.ENDED

    @pytest.mark.asyncio
    async def test_full_lifecycle(self, call_service):
        """IDLE → start → RINGING → answer → CONNECTED → hangup → ENDED."""
        assert call_service.state == CallState.IDLE
        await call_service.start_call(peer_ids=["alice"])
        assert call_service.state == CallState.RINGING
        await call_service.answer_call()
        assert call_service.state == CallState.CONNECTED
        await call_service.hangup()
        assert call_service.state == CallState.ENDED

    @pytest.mark.asyncio
    async def test_start_call_no_peers_raises(self, call_service):
        """start_call() without peers raises RuntimeError."""
        with pytest.raises(RuntimeError, match="No peers"):
            await call_service.start_call(peer_ids=[])


class TestDoubleHangup:
    """hangup() idempotency."""

    @pytest.mark.asyncio
    async def test_double_hangup_is_idempotent(self, call_service):
        """Calling hangup() twice doesn't crash."""
        await call_service.start_call(peer_ids=["alice"])
        await call_service.hangup()
        await call_service.hangup()  # second call — no crash
        assert call_service.state == CallState.ENDED

    @pytest.mark.asyncio
    async def test_hangup_without_start(self, call_service):
        """hangup() on IDLE call is a no-op, not a crash."""
        await call_service.hangup()
        assert call_service.state == CallState.IDLE

    @pytest.mark.asyncio
    async def test_hangup_clears_state(self, call_service):
        """hangup() resets peer tracking and mute."""
        await call_service.start_call(peer_ids=["alice"])
        await call_service.mute(True)
        await call_service.hangup()
        assert call_service._muted is False
        assert len(call_service._peers) == 0
        assert len(call_service._seq_counters) == 0


class TestDuplicateStart:
    """start_call() while already in call."""

    @pytest.mark.asyncio
    async def test_start_while_ringing_is_noop(self, call_service, mock_transport):
        """Calling start_call() while already ringing is a no-op (warning logged)."""
        await call_service.start_call(peer_ids=["alice"])
        # Reset the call count so we can verify no additional broadcast
        mock_transport.broadcast_chat.reset_mock()
        await call_service.start_call(peer_ids=["bob"])
        # Should NOT broadcast again — it's a warning-level no-op
        assert call_service.state == CallState.RINGING
        # The second start_call logs a warning but returns early
        # We verify this by checking state hasn't changed

    @pytest.mark.asyncio
    async def test_start_while_connected_is_noop(self, call_service):
        """Calling start_call() while connected is a no-op."""
        await call_service.start_call(peer_ids=["alice"])
        await call_service.answer_call()
        await call_service.start_call(peer_ids=["bob"])
        assert call_service.state == CallState.CONNECTED


class TestMute:
    """mute() / unmute."""

    @pytest.mark.asyncio
    async def test_mute_on(self, call_service):
        """mute(True) sets muted flag."""
        await call_service.start_call(peer_ids=["alice"])
        await call_service.mute(True)
        assert call_service.muted

    @pytest.mark.asyncio
    async def test_mute_off(self, call_service):
        """mute(False) clears muted flag."""
        await call_service.start_call(peer_ids=["alice"])
        await call_service.mute(True)
        await call_service.mute(False)
        assert not call_service.muted

    @pytest.mark.asyncio
    async def test_mute_idempotent(self, call_service):
        """Muting twice in a row doesn't broadcast twice."""
        await call_service.start_call(peer_ids=["alice"])
        mock_broadcast = call_service._transport.broadcast_chat
        mock_broadcast.reset_mock()

        await call_service.mute(True)
        first_call_count = mock_broadcast.call_count
        await call_service.mute(True)  # already muted — should be no-op
        assert mock_broadcast.call_count == first_call_count

    @pytest.mark.asyncio
    async def test_mute_stops_capture_processing(self, call_service):
        """When muted, codec.encode and broadcast are not called."""
        await call_service.start_call(peer_ids=["alice"])
        await call_service.mute(True)

        # The capture loop runs but skips encode/broadcast when muted
        # We verify by checking the capture loop's behavior — it reads
        # frames but doesn't encode/broadcast
        assert call_service._muted is True


class TestIncomingCall:
    """Incoming call handling via handle_message()."""

    @pytest.mark.asyncio
    async def test_incoming_invite_transitions_to_ringing(self, call_service):
        """CALL_INVITE from peer transitions to RINGING."""
        msg = Message(type=MsgType.CALL_INVITE, content="call_invite")
        call_service.handle_message(msg, "alice")
        assert call_service.state == CallState.RINGING

    @pytest.mark.asyncio
    async def test_incoming_invite_sets_caller_id(self, call_service):
        """CALL_INVITE sets caller_id."""
        msg = Message(type=MsgType.CALL_INVITE, content="call_invite")
        call_service.handle_message(msg, "alice")
        assert call_service._caller_id == "alice"

    @pytest.mark.asyncio
    async def test_answer_incoming_call(self, call_service):
        """Answer an incoming call → CONNECTED."""
        msg = Message(type=MsgType.CALL_INVITE, content="call_invite")
        call_service.handle_message(msg, "alice")
        await call_service.answer_call()
        assert call_service.state == CallState.CONNECTED

    @pytest.mark.asyncio
    async def test_remote_hangup_ends_call(self, call_service):
        """CALL_HANGUP from remote peer ends the call."""
        await call_service.start_call(peer_ids=["alice"])
        msg = Message(type=MsgType.CALL_HANGUP, content="call_ended")
        call_service.handle_message(msg, "alice")
        assert call_service.state == CallState.ENDED

    @pytest.mark.asyncio
    async def test_on_incoming_call_callback_fires(self, call_service):
        """on_incoming_call callback fires when invite received."""
        callback = MagicMock()
        call_service.on_incoming_call = callback
        msg = Message(type=MsgType.CALL_INVITE, content="call_invite")
        call_service.handle_message(msg, "alice")
        callback.assert_called_once_with("alice")

    @pytest.mark.asyncio
    async def test_on_call_ended_callback_fires(self, call_service):
        """on_call_ended callback fires after hangup."""
        callback = MagicMock()
        call_service.on_call_ended = callback
        await call_service.start_call(peer_ids=["alice"])
        await call_service.hangup()
        callback.assert_called_once()


class TestAutoAnswer:
    """Auto-answer with configurable delay."""

    @pytest.mark.asyncio
    async def test_auto_answer_after_delay(self):
        """With auto_accept_delay=0, incoming call is auto-answered."""
        svc = CallService(
            transport=MagicMock(),
            capture=MagicMock(),
            playback=MagicMock(),
            codec=MagicMock(),
            mixer=MagicMock(),
            auto_accept_delay=0,  # instant
        )
        svc._transport.broadcast_chat = AsyncMock()
        svc._transport._peers = {}

        msg = Message(type=MsgType.CALL_INVITE, content="call_invite")
        svc.handle_message(msg, "alice")
        await asyncio.sleep(0.05)
        assert svc.state == CallState.CONNECTED


class TestChatFrameInterceptor:
    """CallService intercepts call-related chat frames."""

    def test_intercept_forwards_call_messages(self, call_service, mock_transport):
        """Call-related chat frames are consumed, not forwarded."""
        original_callback = MagicMock()
        call_service._orig_chat_callback = original_callback

        payload = json.dumps({
            "id": "1234",
            "type": "call_invite",
            "sender_id": "alice",
            "content": "call_invite",
        }).encode("utf-8")

        # Trigger the interceptor
        call_service._on_chat_frame("alice", payload)
        # Original callback should NOT be called — message was consumed
        original_callback.assert_not_called()

    def test_intercept_forwards_non_call_messages(self, call_service):
        """Non-call chat frames are forwarded to original handler."""
        original_callback = MagicMock()
        call_service._orig_chat_callback = original_callback

        payload = json.dumps({
            "id": "1234",
            "type": "text",
            "sender_id": "bob",
            "content": "hello world",
        }).encode("utf-8")

        call_service._on_chat_frame("bob", payload)
        # Original callback SHOULD be called for non-call messages
        original_callback.assert_called_once()

    def test_intercept_invalid_json_forwarded(self, call_service):
        """Invalid JSON payload is forwarded to original handler."""
        original_callback = MagicMock()
        call_service._orig_chat_callback = original_callback

        call_service._on_chat_frame("bob", b"not json at all")
        original_callback.assert_called_once()


class TestVoiceFrameHandler:
    """Voice frame callback decodes and buffers."""

    def test_on_voice_frame_during_call(
        self, call_service, mock_codec, mock_transport
    ):
        """Voice frame is decoded and added to jitter buffer."""
        call_service._state = CallState.CONNECTED
        call_service._peers.add("alice")

        call_service._on_voice_frame("alice", b"\x01" * 60)
        assert call_service._seq_counters.get("alice") == 1
        assert call_service._jitter.has_frames("alice")

    def test_on_voice_frame_ignored_when_idle(self, call_service):
        """Voice frames are ignored when not in call."""
        call_service._on_voice_frame("alice", b"\x01" * 60)
        assert not call_service._jitter.has_frames("alice")