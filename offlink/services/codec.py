"""Opus voice codec wrapper using opuslib-next.

Provides encode/decode of 16kHz mono PCM audio at configurable
bitrate and frame duration. Designed for OffLink's P2P voice intercom.
"""

import opuslib_next as opuslib

VALID_FRAME_MS = (10, 20, 40)
DEFAULT_RATE = 16000
DEFAULT_CHANNELS = 1
DEFAULT_FRAME_MS = 20
DEFAULT_BITRATE = 32000


class VoiceCodec:
    """Opus voice codec wrapping encoder and decoder.

    Typical 20ms frame: 640 bytes PCM in -> Opus packet (~20-60 bytes) -> 640 bytes PCM out.
    """

    def __init__(
        self,
        rate: int = DEFAULT_RATE,
        channels: int = DEFAULT_CHANNELS,
        frame_ms: int = DEFAULT_FRAME_MS,
        bitrate: int = DEFAULT_BITRATE,
    ):
        """Initialise Opus encoder and decoder.

        Args:
            rate: Sample rate in Hz (default 16000).
            channels: Number of channels (default 1, mono).
            frame_ms: Frame duration in ms -- 10, 20, or 40 (default 20).
            bitrate: Target bitrate in bps (default 32000).

        Raises:
            ValueError: If frame_ms is not 10, 20, or 40.
        """
        if frame_ms not in VALID_FRAME_MS:
            raise ValueError(
                f"frame_ms must be one of {VALID_FRAME_MS}, got {frame_ms}"
            )

        self._rate = rate
        self._channels = channels
        self._frame_ms = frame_ms
        self._frame_size = rate * frame_ms // 1000

        self._encoder = opuslib.Encoder(rate, channels, opuslib.APPLICATION_VOIP)
        self._encoder.bitrate = bitrate

        self._decoder = opuslib.Decoder(rate, channels)

    @property
    def frame_size(self) -> int:
        """Samples per frame (e.g. 320 for 20ms at 16kHz)."""
        return self._frame_size

    @property
    def frame_ms(self) -> int:
        """Frame duration in milliseconds."""
        return self._frame_ms

    @property
    def bitrate(self) -> int:
        """Current encoder bitrate in bps."""
        return self._encoder.bitrate

    def encode(self, pcm: bytes) -> bytes:
        """Encode raw PCM bytes into an Opus packet.

        Args:
            pcm: Raw 16-bit signed PCM audio data.
                 Must be exactly frame_size * channels * 2 bytes.

        Returns:
            Compressed Opus bytes (typically 20-60 bytes for 20ms voice).
        """
        return self._encoder.encode(pcm, self._frame_size)

    def decode(self, opus: bytes) -> bytes:
        """Decode an Opus packet back to raw PCM bytes.

        Args:
            opus: Compressed Opus packet from encode().

        Returns:
            Decompressed 16-bit signed PCM audio data.
            Length = frame_size * channels * 2 bytes.
        """
        return self._decoder.decode(opus, self._frame_size)

    def set_bitrate(self, bps: int) -> None:
        """Change the encoder bitrate.

        Args:
            bps: Target bitrate in bits per second.
        """
        self._encoder.bitrate = bps
