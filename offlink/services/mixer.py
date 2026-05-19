"""Multi-peer audio mixer.

Sums PCM frames from multiple peers into a single mixed output.
Frame size: 640 bytes = 320 int16 samples = 20ms at 16kHz.
"""

from __future__ import annotations

import array
from typing import Dict, Optional, Union

FRAME_SIZE = 640
SAMPLE_COUNT = FRAME_SIZE // 2
MAX_PCM = 32767
MIN_PCM = -32768  # full int16 range
MIN_PCM_CLAMP = -32767  # clamp to avoid overflow edge (not -32768)


class AudioMixer:
    """Multi-peer audio mixer.

    Each peer feeds 640-byte PCM frames. mix() returns a single
    640-byte frame summing all peers with clamping.

    Thread-safety: Not guaranteed. Call from a single thread or
    synchronise externally.
    """

    def __init__(self) -> None:
        self._peers: Dict[str, Optional[bytes]] = {}
        """peer_id -> frame bytes or None if no frame this cycle."""

    # --- Peer management -----------------------------------------------------

    def add_peer(self, peer_id: str) -> None:
        """Register a peer for mixing.

        Args:
            peer_id: Unique peer identifier.
        """
        if peer_id not in self._peers:
            self._peers[peer_id] = None

    def remove_peer(self, peer_id: str) -> None:
        """Unregister a peer from mixing.

        Args:
            peer_id: Peer to remove. Silently ignored if not present.
        """
        self._peers.pop(peer_id, None)

    @property
    def peer_count(self) -> int:
        """Number of registered peers."""
        return len(self._peers)

    # --- Frame ingestion -----------------------------------------------------

    def add_frame(self, peer_id: str, pcm_bytes: bytes) -> None:
        """Feed a PCM frame from a peer for the next mix cycle.

        Args:
            peer_id: Source peer identifier.
            pcm_bytes: Exactly 640 bytes of 16-bit signed PCM.

        Raises:
            ValueError: If pcm_bytes is not exactly 640 bytes or
                        peer_id is not registered.
        """
        if peer_id not in self._peers:
            raise ValueError(f"Unknown peer: {peer_id}")
        if len(pcm_bytes) != FRAME_SIZE:
            raise ValueError(
                f"Frame must be {FRAME_SIZE} bytes, got {len(pcm_bytes)}"
            )
        self._peers[peer_id] = pcm_bytes

    # --- Mixing --------------------------------------------------------------

    def mix(self) -> bytes:
        """Mix all received frames into a single 640-byte PCM frame.

        Returns:
            640 bytes of mixed 16-bit signed PCM audio.

        Behaviour by peer count:
            - 0 peers: 640 bytes of silence (all \\x00).
            - 1 peer:  the peer's frame returned directly (optimisation).
            - 2+:      per-sample sum clamped to [-32767, 32767].
        """
        frames = [v for v in self._peers.values() if v is not None]

        if not frames:
            return b"\x00" * FRAME_SIZE

        if len(frames) == 1:
            return frames[0]

        # Multi-peer mix: sum with clamping.
        # Convert each frame to an array of signed shorts.
        int_frames = [array.array("h", f) for f in frames]
        mixed = array.array("h", [0]) * SAMPLE_COUNT

        for i in range(SAMPLE_COUNT):
            total = sum(f[i] for f in int_frames)
            # Clamp to [-32767, 32767] to avoid overflow edge cases
            if total > MAX_PCM:
                total = MAX_PCM
            elif total < MIN_PCM:
                total = MIN_PCM
            mixed[i] = total

        return mixed.tobytes()

    # --- Reset ---------------------------------------------------------------

    def clear(self) -> None:
        """Reset all peer frames for a new mix cycle.

        Peer registrations are preserved; only the current frame
        data is cleared.
        """
        for peer_id in self._peers:
            self._peers[peer_id] = None

    # --- Query ---------------------------------------------------------------

    def has_data(self) -> bool:
        """Check if any peers have submitted frames for the current cycle.

        Returns:
            True if at least one peer has a frame to mix.
        """
        return any(v is not None for v in self._peers.values())
