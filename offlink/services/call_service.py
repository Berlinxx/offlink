"""OffLink call orchestrator with audio pipelines and state machine.

The ``CallService`` manages the full lifecycle of a voice call:

- State machine: ``IDLE → RINGING → CONNECTED → ENDED``
- Three concurrent pipelines:
  1. **Capture** (async task): read mic → encode Opus → broadcast
  2. **Receive** (transport callback): decode Opus → per-peer jitter buffer
  3. **Playback** (async task): jitter buffer → mix → play
- Auto-answer with configurable delay

The service injects itself as the transport's ``on_chat_frame`` handler to
intercept call-related messages (CALL_INVITE, CALL_ANSWER, CALL_HANGUP,
MUTE). Non-call chat frames are forwarded to the original handler.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import struct
import time
from bisect import insort
from threading import Lock
from typing import Callable, Optional

from offlink.models.enums import CallState, MsgType
from offlink.models.message import Message
from offlink.services.protocol import FRAME_TYPE_VOICE, FRAME_TYPE_CHAT

logger = logging.getLogger(__name__)

# 20 ms of 16 kHz 16-bit mono PCM
FRAME_SIZE = 640


class CallService:
    """Central call orchestrator managing audio pipelines and state.

    Injects itself as the transport's ``on_chat_frame`` handler to
    intercept call-related messages. Non-call chat frames are forwarded
    to the original handler.

    Usage::

        svc = CallService(transport, capture, playback, codec, mixer)

        # Outgoing call
        await svc.start_call(["peer-1", "peer-2"])
        ...
        await svc.hangup()

        # Incoming call (auto-answered after ``auto_accept_delay`` s)
        # (CallService intercepts CALL_INVITE automatically)
    """

    # ------------------------------------------------------------------
    # Jitter Buffer (inner class)
    # ------------------------------------------------------------------

    class JitterBuffer:
        """Per-peer jitter buffer with sequence ordering and age dropping.

        Maintains a sorted deque per peer, up to ``MAX_DEPTH`` (3) frames.
        Frames older than ``MAX_AGE_MS`` (100) are evicted on insert and
        pop.
        """

        MAX_DEPTH = 3
        MAX_AGE_MS = 100

        def __init__(self) -> None:
            # peer_id -> [(seq, timestamp, pcm_bytes)]  sorted by seq
            self._buffers: dict[str, list[tuple[int, float, bytes]]] = {}

        def add(self, peer_id: str, seq: int, pcm: bytes) -> None:
            """Insert a frame into the peer's buffer.

            Args:
                peer_id: Source peer identifier.
                seq: Monotonically increasing sequence number (per peer).
                pcm: 640-byte PCM frame.
            """
            now = time.time()
            buf = self._buffers.setdefault(peer_id, [])
            self._drop_stale(buf, now)
            insort(buf, (seq, now, pcm))
            if len(buf) > self.MAX_DEPTH:
                buf.pop(0)  # drop oldest seq

        def pop(self, peer_id: str) -> Optional[bytes]:
            """Pop the next frame for *peer_id*.

            Returns the frame bytes, or ``None`` if the buffer is empty
            (or all frames were stale).
            """
            buf = self._buffers.get(peer_id)
            if not buf:
                return None
            self._drop_stale(buf, time.time())
            if not buf:
                return None
            _, _, pcm = buf.pop(0)
            return pcm

        def has_frames(self, peer_id: str) -> bool:
            """Return ``True`` if *peer_id* has buffered frames."""
            buf = self._buffers.get(peer_id)
            if not buf:
                return False
            self._drop_stale(buf, time.time())
            return len(buf) > 0

        def clear(self, peer_id: Optional[str] = None) -> None:
            """Clear buffer for *peer_id*, or all buffers if ``None``."""
            if peer_id is not None:
                self._buffers.pop(peer_id, None)
            else:
                self._buffers.clear()

        @staticmethod
        def _drop_stale(buf: list, now: float) -> None:
            """Remove frames whose timestamp is older than ``MAX_AGE_MS``."""
            cutoff = now - (CallService.JitterBuffer.MAX_AGE_MS / 1000.0)
            while buf and buf[0][1] < cutoff:
                buf.pop(0)

    # ------------------------------------------------------------------
    # Constructor
    # ------------------------------------------------------------------

    def __init__(
        self,
        transport,
        capture,
        playback,
        codec,
        mixer,
        auto_accept_delay: float = 3.0,
    ) -> None:
        """Initialise the call orchestrator.

        Args:
            transport: ``TransportService`` instance for sending/receiving
                frames.
            capture: ``PulseCapture`` instance for mic input.
            playback: ``PulsePlayback`` instance for speaker output.
            codec: ``VoiceCodec`` instance for Opus encode/decode.
            mixer: ``AudioMixer`` instance for mixing peer audio.
            auto_accept_delay: Seconds before auto-answering an incoming
                call. Set to ``-1`` to disable. Default ``3.0``.
        """
        self._transport = transport
        self._capture = capture
        self._playback = playback
        self._codec = codec
        self._mixer = mixer
        self._auto_accept_delay = auto_accept_delay

        # ── State ────────────────────────────────────────────────
        self._state: CallState = CallState.IDLE
        self._running = False
        self._muted = False
        self._hangup_done = False
        self._hangup_done = False  # extra idempotency guard for hangup()

        # ── Peer tracking ────────────────────────────────────────
        self._peers: set[str] = set()
        self._caller_id: Optional[str] = None

        # ── Async tasks ──────────────────────────────────────────
        self._capture_task: Optional[asyncio.Task] = None
        self._playback_task: Optional[asyncio.Task] = None
        self._auto_answer_task: Optional[asyncio.Task] = None

        # ── Per-peer sequence counters for jitter buffer ─────────
        self._seq_counters: dict[str, int] = {}

        # ── Jitter buffer ────────────────────────────────────────
        self._jitter = CallService.JitterBuffer()

        # ── Wire receive pipeline (Pipeline 2) ───────────────────
        if self._transport is not None:
            self._transport.on_voice_frame = self._on_voice_frame

        # ── Intercept chat frames for call messages ──────────────
        if self._transport is not None:
            self._orig_chat_callback = self._transport.on_chat_frame
            self._transport.on_chat_frame = self._on_chat_frame
        else:
            self._orig_chat_callback = None

        # ── Mute lock ────────────────────────────────────────────
        self._mute_lock = asyncio.Lock()

        # ── External callbacks ───────────────────────────────────
        self.on_incoming_call: Optional[Callable[[str], None]] = None
        """Called when a CALL_INVITE is received.  Args: ``(peer_id)``."""
        self.on_call_ended: Optional[Callable[[], None]] = None
        """Called when the call ends (local or remote hangup)."""

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def state(self) -> CallState:
        """Current call state."""
        return self._state

    @property
    def is_in_call(self) -> bool:
        """``True`` if the state is RINGING or CONNECTED."""
        return self._state in (CallState.RINGING, CallState.CONNECTED)

    @property
    def muted(self) -> bool:
        """``True`` if the local microphone is muted."""
        return self._muted

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def start_call(
        self, peer_ids: Optional[list[str]] = None
    ) -> None:
        """Initiate a voice call.

        Transitions: ``IDLE → RINGING``.

        Broadcasts a ``CALL_INVITE`` message via the transport's chat
        channel, then starts all three pipelines.

        Args:
            peer_ids: Peers to call. If ``None``, calls every peer
                currently connected to the transport.

        Raises:
            RuntimeError: If not in ``IDLE`` state, or no peers given.
        """
        if self._state != CallState.IDLE:
            logger.warning(
                "Ignoring duplicate start_call (state=%s)", self._state.value,
            )
            return

        if peer_ids is None:
            if self._transport is not None:
                self._peers = set(self._transport._peers.keys())
            else:
                raise RuntimeError("No transport available to enumerate peers")
        else:
            self._peers = set(peer_ids)

        if not self._peers:
            raise RuntimeError("No peers to call")

        self._state = CallState.RINGING
        self._running = True

        # Broadcast CALL_INVITE
        msg = Message(type=MsgType.CALL_INVITE, content="call_invite")
        await self._broadcast_message(msg)

        logger.info(
            "Call initiated to %d peer(s): %s",
            len(self._peers), ", ".join(sorted(self._peers)),
        )
        self._start_pipelines()

    async def answer_call(self) -> None:
        """Answer an incoming call.

        Transitions: ``RINGING → CONNECTED``.

        Plays a 440 Hz 200 ms beep on the local speaker, broadcasts
        a ``CALL_ANSWER`` message, and starts the capture and playback
        pipelines.

        Raises:
            RuntimeError: If not in ``RINGING`` state.
        """
        if self._state != CallState.RINGING:
            raise RuntimeError(
                f"Cannot answer call in state {self._state.value}"
            )

        self._state = CallState.CONNECTED
        self._running = True

        # Play answer beep  (before pipelines take over the speaker)
        await self._play_beep()

        # Broadcast CALL_ANSWER
        msg = Message(type=MsgType.CALL_ANSWER, content="call_answered")
        await self._broadcast_message(msg)

        logger.info("Call answered")
        self._start_pipelines()

    async def hangup(self) -> None:
        """End the current call.

        Transitions: any state → ``ENDED``.

        Stops all pipeline tasks, broadcasts a ``CALL_HANGUP`` message,
        and resets internal state.  Idempotent — safe to call multiple
        times.
        """
        if self._hangup_done or self._state == CallState.IDLE:
            return
        self._hangup_done = True

        self._running = False
        self._state = CallState.ENDED

        # Cancel auto-answer timer (handle CancelledError gracefully)
        if self._auto_answer_task is not None:
            self._auto_answer_task.cancel()
            self._auto_answer_task = None

        # Cancel pipeline tasks
        self._cancel_pipelines()

        # Broadcast CALL_HANGUP
        msg = Message(type=MsgType.CALL_HANGUP, content="call_ended")
        try:
            await self._broadcast_message(msg)
        except Exception:
            logger.exception("Failed to broadcast CALL_HANGUP")

        # Reset internal state
        self._jitter.clear()
        self._peers.clear()
        self._seq_counters.clear()
        self._caller_id = None
        async with self._mute_lock:
            self._muted = False

        logger.info("Call ended")

        # Fire callback
        if self.on_call_ended is not None:
            try:
                self.on_call_ended()
            except Exception:
                logger.exception("on_call_ended callback failed")

    async def mute(self, on: bool = True) -> None:
        """Mute or unmute the local microphone.

        When muted, the capture pipeline skips the encode/broadcast
        step but continues reading frames from the mic (so the device
        stays active).

        Args:
            on: ``True`` to mute, ``False`` to unmute.
        """
        async with self._mute_lock:
            if self._muted == on:
                return  # already in requested state
            self._muted = on
        msg = Message(
            type=MsgType.MUTE,
            content=f"mute:{'on' if on else 'off'}",
        )
        await self._broadcast_message(msg)
        logger.info("Microphone %s", "muted" if on else "unmuted")

    # ------------------------------------------------------------------
    # Message handling (call-related)
    # ------------------------------------------------------------------

    def handle_message(self, msg: Message, peer_id: str) -> None:
        """Process an incoming call-related message.

        This is called automatically by the chat frame interceptor
        (``_on_chat_frame``), but can also be invoked externally for
        manual routing.

        Args:
            msg: The parsed ``Message`` object.
            peer_id: The peer who sent the message.
        """
        if msg.type == MsgType.CALL_INVITE:
            self._handle_invite(peer_id)
        elif msg.type == MsgType.CALL_ANSWER:
            self._handle_answer(peer_id)
        elif msg.type == MsgType.CALL_HANGUP:
            self._handle_remote_hangup(peer_id)
        elif msg.type == MsgType.MUTE:
            logger.debug("Peer %s %s", peer_id, msg.content)

    # ------------------------------------------------------------------
    # Internal message handlers
    # ------------------------------------------------------------------

    def _handle_invite(self, peer_id: str) -> None:
        """Process incoming CALL_INVITE."""
        if self._state != CallState.IDLE:
            logger.warning(
                "Ignoring CALL_INVITE from %s in state %s",
                peer_id, self._state.value,
            )
            return

        self._state = CallState.RINGING
        self._hangup_done = False
        self._caller_id = peer_id
        self._peers.add(peer_id)

        logger.info("Incoming call from peer <%s>", peer_id)

        # Fire incoming-call callback
        if self.on_incoming_call is not None:
            try:
                self.on_incoming_call(peer_id)
            except Exception:
                logger.exception("on_incoming_call callback failed")

        # Auto-answer if enabled
        if self._auto_accept_delay >= 0:
            self._auto_answer_task = asyncio.create_task(
                self._delayed_answer()
            )

    def _handle_answer(self, peer_id: str) -> None:
        """Process incoming CALL_ANSWER."""
        if self._state != CallState.RINGING:
            logger.warning(
                "Ignoring CALL_ANSWER from %s in state %s",
                peer_id, self._state.value,
            )
            return

        self._state = CallState.CONNECTED
        self._peers.add(peer_id)
        logger.info("Call answered by peer <%s>", peer_id)

    def _handle_remote_hangup(self, peer_id: str) -> None:
        """Process incoming CALL_HANGUP."""
        if not self.is_in_call:
            return

        self._peers.discard(peer_id)
        logger.info("Peer <%s> hung up (remote)", peer_id)

        # If no peers remain, end the call silently (no broadcast)
        if not self._peers:
            self._set_ended_internal()

    def _set_ended_internal(self) -> None:
        """Synchronously set end-of-call state without broadcasting.

        Used by ``_handle_remote_hangup()`` (called from sync
        ``handle_message``).  Does NOT broadcast ``CALL_HANGUP``
        to avoid echoing back to the remote peer.
        """
        if self._state == CallState.ENDED or self._hangup_done:
            return
        self._running = False
        self._state = CallState.ENDED
        self._hangup_done = True
        self._jitter.clear()
        self._peers.clear()
        self._seq_counters.clear()
        self._caller_id = None
        self._muted = False
        logger.info("Call ended (remote)")
        if self.on_call_ended is not None:
            try:
                self.on_call_ended()
            except Exception:
                logger.exception("on_call_ended callback failed")

    async def _remote_end(self) -> None:
        """End call because all remote peers disconnected.

        Same as ``hangup()`` but does **not** broadcast another
        ``CALL_HANGUP`` (which would loop back to the peer).

        Cancels pipeline tasks and the auto-answer timer, then
        delegates to the synchronous ``_set_ended_internal()``.
        """
        if self._state == CallState.ENDED or self._hangup_done:
            return

        if self._auto_answer_task is not None:
            self._auto_answer_task.cancel()
            self._auto_answer_task = None

        self._cancel_pipelines()

        self._set_ended_internal()

    async def _delayed_answer(self) -> None:
        """Auto-answer after the configured delay."""
        try:
            await asyncio.sleep(self._auto_accept_delay)
            if self._state == CallState.RINGING:
                logger.info(
                    "Auto-answering call after %.1fs delay",
                    self._auto_accept_delay,
                )
                await self.answer_call()
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------
    # Pipelines
    # ------------------------------------------------------------------

    def _start_pipelines(self) -> None:
        """Start capture and playback asyncio tasks.

        Pipeline 2 (receive / jitter buffer) is callback-driven and
        was already wired in ``__init__``.
        """
        if self._capture_task is None or self._capture_task.done():
            self._capture_task = asyncio.create_task(self._capture_loop())
        if self._playback_task is None or self._playback_task.done():
            self._playback_task = asyncio.create_task(self._playback_loop())

    def _cancel_pipelines(self) -> None:
        """Cancel both pipeline tasks with timeout."""
        for task_ref in ("_capture_task", "_playback_task"):
            task = getattr(self, task_ref, None)
            if task is None:
                continue
            task.cancel()
            setattr(self, task_ref, None)

    async def _capture_loop(self) -> None:
        """Pipeline 1: Capture → Encode → Broadcast (20 ms loop).

        Reads a 640-byte PCM frame from the mic, encodes it with Opus,
        and broadcasts the compressed frame to all peers via the voice
        channel.

        When muted (``_muted == True``), the encode/broadcast step is
        skipped, but the mic read continues.  This keeps the capture
        device active and avoids delay when unmuting.
        """
        try:
            while self._running:
                try:
                    if self._capture is None:
                        await asyncio.sleep(0.020)
                        continue
                    pcm = await self._capture.read_frame()
                    if not self._muted and self._codec is not None and self._transport is not None:
                        opus = self._codec.encode(pcm)
                        await self._transport.broadcast_voice(opus)
                    # Yield at the nominal frame rate even when muted
                    await asyncio.sleep(0.020)
                except asyncio.CancelledError:
                    break
                except Exception:
                    logger.exception("Capture loop error")
                    await asyncio.sleep(0.020)
        except asyncio.CancelledError:
            pass

    def _on_voice_frame(self, peer_id: str, opus_frame: bytes) -> None:
        """Pipeline 2 (receive): Decode → Jitter buffer.

        Called by the transport for every incoming voice frame.
        Decodes the Opus packet and inserts the PCM into the per-peer
        jitter buffer with an incrementing sequence number.
        """
        if not self.is_in_call or self._codec is None:
            return
        try:
            pcm = self._codec.decode(opus_frame)
            seq = self._seq_counters.get(peer_id, 0)
            self._seq_counters[peer_id] = seq + 1
            self._jitter.add(peer_id, seq, pcm)
        except Exception:
            logger.exception(
                "Error processing voice frame from %s", peer_id
            )

    async def _playback_loop(self) -> None:
        """Pipeline 3: Jitter buffer → Mix → Play (20 ms loop).

        Collects one PCM frame from each peer's jitter buffer, mixes
        them together, and sends the mixed frame to the speaker via
        ``play_frame``.
        """
        try:
            while self._running:
                try:
                    # Collect frames from jitter buffers
                    if self._mixer is not None:
                        for peer_id in list(self._peers):
                            frame = self._jitter.pop(peer_id)
                            if frame is not None:
                                self._mixer.add_frame(peer_id, frame)

                        # Mix and play
                        mixed = self._mixer.mix()
                        if self._playback is not None:
                            await self._playback.play_frame(mixed)
                        self._mixer.clear()

                    await asyncio.sleep(0.020)
                except asyncio.CancelledError:
                    break
                except Exception:
                    logger.exception("Playback loop error")
                    await asyncio.sleep(0.020)
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------
    # Chat frame interceptor
    # ------------------------------------------------------------------

    def _on_chat_frame(self, peer_id: str, payload: bytes) -> None:
        """Intercept chat frames to route call messages.

        Call-related messages (CALL_INVITE, CALL_ANSWER, CALL_HANGUP,
        MUTE) are consumed here.  All other chat frames are forwarded
        to the original ``on_chat_frame`` handler (set by ChatService,
        etc.).
        """
        try:
            data = json.loads(payload.decode("utf-8"))
            msg = Message.from_dict(data)
            if msg.type in (
                MsgType.CALL_INVITE,
                MsgType.CALL_ANSWER,
                MsgType.CALL_HANGUP,
                MsgType.MUTE,
            ):
                self.handle_message(msg, peer_id)
                return  # consumed
        except (json.JSONDecodeError, UnicodeDecodeError, KeyError, ValueError):
            pass

        # Forward non-call frames to original handler
        if self._orig_chat_callback is not None:
            try:
                self._orig_chat_callback(peer_id, payload)
            except Exception:
                logger.exception("Original chat callback failed")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _broadcast_message(self, msg: Message) -> None:
        """Encode *msg* as JSON and broadcast over the chat channel."""
        if self._transport is None:
            return
        payload = json.dumps(msg.to_dict()).encode("utf-8")
        await self._transport.broadcast_chat(payload)

    async def _play_beep(self) -> None:
        """Generate and play a 440 Hz sine wave beep for 200 ms.

        The beep plays through the local speaker (via ``_playback``)
        to indicate the call was answered.  It produces 10 frames of
        640 bytes each, played with 20 ms spacing.
        """
        if self._playback is None:
            return
        sample_rate = 16000
        frequency = 440.0
        duration_samples = sample_rate * 200 // 1000  # 3200 samples
        amplitude = 8192  # ~25 % of max to avoid clipping

        samples = bytearray(duration_samples * 2)
        for i in range(duration_samples):
            value = int(
                math.sin(2 * math.pi * frequency * i / sample_rate)
                * amplitude
            )
            struct.pack_into("<h", samples, i * 2, value)

        # Play in 640-byte frames with 20 ms spacing
        for offset in range(0, len(samples), FRAME_SIZE):
            frame = bytes(samples[offset:offset + FRAME_SIZE])
            if len(frame) < FRAME_SIZE:
                frame = frame.ljust(FRAME_SIZE, b"\x00")
            await self._playback.play_frame(frame)
            await asyncio.sleep(0.020)
