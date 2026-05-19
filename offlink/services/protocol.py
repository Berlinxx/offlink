"""OffLink wire protocol framing.

Frame format:
    Bytes 0-3: Total payload length (uint32, big-endian) = 1 + len(payload)
    Byte 4:    Frame type (uint8)
                 0 = voice (raw Opus data)
                 1 = chat (JSON bytes)
                 2 = ping
                 3 = pong
                 4 = ack
    Bytes 5+:  Payload bytes
"""

import struct
import asyncio

MAX_FRAME_SIZE = 65535

FRAME_TYPE_VOICE = 0
FRAME_TYPE_CHAT = 1
FRAME_TYPE_PING = 2
FRAME_TYPE_PONG = 3
FRAME_TYPE_ACK = 4


class ProtocolError(Exception):
    """Protocol framing error."""
    pass


def encode_frame(frame_type: int, payload: bytes) -> bytes:
    """Encode a frame: [4B length][1B type][payload].

    Total encoded length is 4 + 1 + len(payload).

    Raises:
        ProtocolError: If frame type is invalid or frame exceeds MAX_FRAME_SIZE.
    """
    if not 0 <= frame_type <= 255:
        raise ProtocolError(f"Invalid frame type: {frame_type}")

    payload_len = len(payload)
    total_length = 1 + payload_len

    if total_length > MAX_FRAME_SIZE:
        raise ProtocolError(
            f"Frame too large: {total_length} > {MAX_FRAME_SIZE}"
        )

    return struct.pack("!I", total_length) + bytes([frame_type]) + payload


def decode_frame(data: bytes) -> tuple[int, bytes]:
    """Decode a frame from bytes.

    Args:
        data: Complete frame bytes (length header + type + payload).

    Returns:
        Tuple of (frame_type, payload).

    Raises:
        ProtocolError: If frame is malformed or length mismatches.
    """
    if len(data) < 5:
        raise ProtocolError(
            f"Frame too short: {len(data)} bytes (minimum 5)"
        )

    total_length = struct.unpack("!I", data[:4])[0]

    if total_length < 1:
        raise ProtocolError(
            f"Invalid total length: {total_length} (must be >= 1)"
        )

    actual_payload_len = len(data) - 4
    if total_length != actual_payload_len:
        raise ProtocolError(
            f"Length mismatch: header says {total_length}, "
            f"actual payload {actual_payload_len}"
        )

    frame_type = data[4]
    payload = data[5:]
    return frame_type, payload


async def read_frame(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    """Read one frame from an asyncio stream.

    Args:
        reader: asyncio StreamReader to read from.

    Returns:
        Tuple of (frame_type, payload).

    Raises:
        ProtocolError: If frame exceeds MAX_FRAME_SIZE.
        asyncio.IncompleteReadError: If connection closes mid-frame.
    """
    header = await reader.readexactly(4)
    total_length = struct.unpack("!I", header)[0]

    if total_length > MAX_FRAME_SIZE:
        raise ProtocolError(
            f"Frame too large: {total_length} > {MAX_FRAME_SIZE}"
        )

    if total_length < 1:
        raise ProtocolError(
            f"Invalid total length: {total_length}"
        )

    body = await reader.readexactly(total_length)
    frame_type = body[0]
    payload = body[1:]
    return frame_type, payload


async def send_frame(
    writer: asyncio.StreamWriter,
    frame_type: int,
    payload: bytes,
) -> None:
    """Send one frame over an asyncio stream.

    Args:
        writer: asyncio StreamWriter to write to.
        frame_type: Frame type byte (0-255).
        payload: Raw payload bytes.

    Raises:
        ProtocolError: If frame type is invalid or frame exceeds MAX_FRAME_SIZE.
    """
    data = encode_frame(frame_type, payload)
    writer.write(data)
    await writer.drain()
