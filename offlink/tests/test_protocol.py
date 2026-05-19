"""Tests for offlink.services.protocol — binary wire framing."""

import struct
import asyncio
import pytest
from offlink.services.protocol import (
    encode_frame,
    decode_frame,
    read_frame,
    send_frame,
    ProtocolError,
    FRAME_TYPE_VOICE,
    FRAME_TYPE_CHAT,
    FRAME_TYPE_PING,
    FRAME_TYPE_PONG,
    FRAME_TYPE_ACK,
    MAX_FRAME_SIZE,
)


class TestEncodeFrame:
    """encode_frame() — binary frame encoding."""

    def test_voice_frame(self):
        """VOICE frame has correct structure."""
        payload = b"\x00" * 100
        frame = encode_frame(FRAME_TYPE_VOICE, payload)
        total_len, ftype = struct.unpack_from("!IB", frame)
        assert total_len == 1 + 100  # 1 byte type + 100 payload
        assert ftype == FRAME_TYPE_VOICE
        assert frame[5:] == payload

    def test_chat_frame(self):
        """CHAT frame has correct structure."""
        payload = b'{"hello": "world"}'
        frame = encode_frame(FRAME_TYPE_CHAT, payload)
        total_len, ftype = struct.unpack_from("!IB", frame)
        assert ftype == FRAME_TYPE_CHAT
        assert total_len == 1 + len(payload)

    def test_ping_frame(self):
        """PING frame has empty payload."""
        frame = encode_frame(FRAME_TYPE_PING, b"")
        total_len, ftype = struct.unpack_from("!IB", frame)
        assert ftype == FRAME_TYPE_PING
        assert total_len == 1  # type byte only
        assert len(frame) == 5

    def test_pong_frame(self):
        """PONG frame has empty payload."""
        frame = encode_frame(FRAME_TYPE_PONG, b"")
        total_len, ftype = struct.unpack_from("!IB", frame)
        assert ftype == FRAME_TYPE_PONG

    def test_ack_frame(self):
        """ACK frame with peer ID payload."""
        payload = b"peer-123"
        frame = encode_frame(FRAME_TYPE_ACK, payload)
        total_len, ftype = struct.unpack_from("!IB", frame)
        assert ftype == FRAME_TYPE_ACK
        assert frame[5:] == payload

    def test_max_payload_size(self):
        """65534 byte payload + 1 byte type = 65535 = MAX_FRAME_SIZE."""
        payload = b"\x01" * 65534
        frame = encode_frame(FRAME_TYPE_VOICE, payload)
        assert len(frame) == 5 + 65534

    def test_payload_too_large(self):
        """Payload > 65534 bytes raises ProtocolError."""
        payload = b"\x01" * 65535  # total would be 1 + 65535 = 65536 > 65535
        with pytest.raises(ProtocolError, match="too large"):
            encode_frame(FRAME_TYPE_VOICE, payload)

    def test_empty_payload(self):
        """Empty payload produces a valid 5-byte frame."""
        frame = encode_frame(FRAME_TYPE_PING, b"")
        assert len(frame) == 5
        total_len = struct.unpack("!I", frame[:4])[0]
        assert total_len == 1

    def test_invalid_frame_type_negative(self):
        """Negative frame type raises ProtocolError."""
        with pytest.raises(ProtocolError, match="frame type"):
            encode_frame(-1, b"")

    def test_invalid_frame_type_256(self):
        """Frame type 256 raises ProtocolError."""
        with pytest.raises(ProtocolError, match="frame type"):
            encode_frame(256, b"")


class TestDecodeFrame:
    """decode_frame() — binary frame decoding."""

    def test_roundtrip(self):
        """Encode then decode returns original type and payload."""
        payload = b"hello world"
        frame = encode_frame(FRAME_TYPE_CHAT, payload)
        ftype, decoded = decode_frame(frame)
        assert ftype == FRAME_TYPE_CHAT
        assert decoded == payload

    def test_roundtrip_empty(self):
        """Encode then decode with empty payload."""
        frame = encode_frame(FRAME_TYPE_PING, b"")
        ftype, decoded = decode_frame(frame)
        assert ftype == FRAME_TYPE_PING
        assert decoded == b""

    def test_roundtrip_max_size(self):
        """Max-size frame roundtrips successfully."""
        payload = b"\x02" * 65534
        frame = encode_frame(FRAME_TYPE_VOICE, payload)
        ftype, decoded = decode_frame(frame)
        assert ftype == FRAME_TYPE_VOICE
        assert decoded == payload

    def test_frame_too_short(self):
        """Fewer than 5 bytes raises ProtocolError."""
        with pytest.raises(ProtocolError, match="too short"):
            decode_frame(b"\x00\x00\x00")

    def test_length_mismatch(self):
        """Header length not matching actual payload raises ProtocolError."""
        # Header says 100 bytes total, but we only provide 10
        data = struct.pack("!I", 100) + b"\x00" + b"\x01" * 5
        with pytest.raises(ProtocolError, match="Length mismatch"):
            decode_frame(data)

    def test_invalid_total_length_zero(self):
        """Total length of 0 raises ProtocolError."""
        data = struct.pack("!I", 0) + b"\x00"
        with pytest.raises(ProtocolError, match="Invalid total length"):
            decode_frame(data)


class TestAsyncFrameIO:
    """read_frame() / send_frame() — asyncio stream I/O."""

    @pytest.mark.asyncio
    async def test_send_and_read_roundtrip(self):
        """A frame is correctly read via read_frame from StreamReader."""
        payload = b"voice-data-here"
        frame = encode_frame(FRAME_TYPE_VOICE, payload)  # 5 bytes header + payload
        reader = asyncio.StreamReader()
        reader.feed_data(frame)
        ftype, decoded = await read_frame(reader)
        assert ftype == FRAME_TYPE_VOICE
        assert decoded == payload

    @pytest.mark.asyncio
    async def test_read_frame_large(self):
        """Very large frame is read correctly."""
        reader = asyncio.StreamReader()
        payload = b"\x03" * 50000
        frame = encode_frame(FRAME_TYPE_CHAT, payload)
        reader.feed_data(frame)
        reader.feed_eof()

        ftype, decoded = await read_frame(reader)
        assert ftype == FRAME_TYPE_CHAT
        assert decoded == payload

    @pytest.mark.asyncio
    async def test_read_frame_incomplete(self):
        """Incomplete frame raises IncompleteReadError."""
        reader = asyncio.StreamReader()
        reader.feed_data(b"\x00\x00\x00\x0a\x01\x02")  # only 8 of 10 bytes
        reader.feed_eof()

        with pytest.raises(asyncio.IncompleteReadError):
            await read_frame(reader)