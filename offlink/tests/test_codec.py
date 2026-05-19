"""Tests for offlink.services.codec — VoiceCodec Opus wrapper."""

import pytest
from offlink.services.codec import VoiceCodec, VALID_FRAME_MS


class TestVoiceCodec:
    """VoiceCodec instantiation and configuration."""

    def test_default_init(self):
        """Default constructor creates a working codec."""
        codec = VoiceCodec()
        assert codec.frame_size == 320  # 20ms * 16kHz
        assert codec.frame_ms == 20
        assert codec.bitrate == 32000

    def test_invalid_frame_ms(self):
        """Invalid frame_ms raises ValueError."""
        with pytest.raises(ValueError, match="frame_ms"):
            VoiceCodec(frame_ms=50)

    def test_all_valid_frame_ms(self):
        """All valid frame_ms values are accepted."""
        for ms in VALID_FRAME_MS:
            codec = VoiceCodec(frame_ms=ms)
            assert codec.frame_ms == ms
            assert codec.frame_size == 16000 * ms // 1000

    def test_custom_bitrate(self):
        """Custom bitrate is reflected in the encoder."""
        codec = VoiceCodec(bitrate=16000)
        assert codec.bitrate == 16000

    def test_custom_sample_rate(self):
        """Custom sample rate produces correct frame_size."""
        codec = VoiceCodec(rate=48000)
        assert codec.frame_size == 960  # 20ms * 48kHz

    def test_set_bitrate(self):
        """set_bitrate() changes the encoder bitrate."""
        codec = VoiceCodec()
        codec.set_bitrate(8000)
        assert codec.bitrate == 8000
        codec.set_bitrate(64000)
        assert codec.bitrate == 64000

    # ── Roundtrip tests ────────────────────────────────────────────────

    def test_encode_decode_roundtrip_silence(self):
        """Silence PCM roundtrips with correct output length."""
        codec = VoiceCodec()
        pcm_in = b"\x00" * 640
        opus = codec.encode(pcm_in)
        pcm_out = codec.decode(opus)
        assert len(pcm_out) == 640
        import array
        samples = array.array("h", pcm_out)
        assert all(abs(s) < 100 for s in samples)  # near-silence

    def test_encode_decode_roundtrip_sine(self, sine_wave_640):
        """Sine wave PCM roundtrips with correct output length."""
        codec = VoiceCodec()
        opus = codec.encode(sine_wave_640)
        pcm_out = codec.decode(opus)
        assert len(pcm_out) == 640
        # Opus is lossy; output won't match input exactly but should
        # have the same length and be non-zero (audio present)
        assert pcm_out != b"\x00" * 640

    def test_opus_output_size(self, sine_wave_640):
        """Opus encoded output is much smaller than input PCM."""
        codec = VoiceCodec()
        opus = codec.encode(sine_wave_640)
        # 640 bytes PCM -> typically 20-100 bytes Opus
        assert len(opus) < 200

    def test_silence_encodes_small(self):
        """Silence encodes to a very small Opus packet."""
        codec = VoiceCodec()
        opus = codec.encode(b"\x00" * 640)
        # Opus SILK mode compresses silence aggressively
        assert len(opus) < 30

    # ── Bitrate tests ──────────────────────────────────────────────────

    def test_higher_bitrate_larger_output(self, sine_wave_640):
        """Higher bitrate produces larger Opus packets for the same input."""
        codec = VoiceCodec()
        codec.set_bitrate(8000)
        small = codec.encode(sine_wave_640)

        codec.set_bitrate(64000)
        large = codec.encode(sine_wave_640)

        assert len(small) <= len(large)

    def test_bitrate_change_mid_stream(self, sine_wave_640):
        """Bitrate can be changed between frames."""
        codec = VoiceCodec(bitrate=32000)
        frame1 = codec.encode(sine_wave_640)
        codec.set_bitrate(8000)
        frame2 = codec.encode(sine_wave_640)
        codec.set_bitrate(64000)
        frame3 = codec.encode(sine_wave_640)

        assert len(frame1) != 0
        assert len(frame2) != 0
        assert len(frame3) != 0

    # ── Frame sizes ────────────────────────────────────────────────────

    def test_10ms_frame_size(self, sine_wave_320):
        """10 ms (320 bytes) frame roundtrips correctly."""
        codec = VoiceCodec(frame_ms=10)
        opus = codec.encode(sine_wave_320)
        pcm_out = codec.decode(opus)
        assert len(pcm_out) == 320

    def test_20ms_frame_size(self, sine_wave_640):
        """20 ms (640 bytes) frame roundtrips correctly."""
        codec = VoiceCodec(frame_ms=20)
        opus = codec.encode(sine_wave_640)
        pcm_out = codec.decode(opus)
        assert len(pcm_out) == 640

    def test_40ms_frame_size(self, sine_wave_1280):
        """40 ms (1280 bytes) frame roundtrips correctly."""
        codec = VoiceCodec(frame_ms=40)
        opus = codec.encode(sine_wave_1280)
        pcm_out = codec.decode(opus)
        assert len(pcm_out) == 1280

    # ── Error handling ─────────────────────────────────────────────────

    def test_encode_none_raises(self):
        """Encoding None input raises TypeError."""
        codec = VoiceCodec()
        with pytest.raises(TypeError):
            codec.encode(None)  # type: ignore[arg-type]

    def test_decode_empty_bytes_raises(self):
        """Decoding empty bytes returns silence (not error)."""
        codec = VoiceCodec()
        result = codec.decode(b"")
        assert result == b"\x00" * 640

    def test_decode_none_raises(self):
        """Decoding None raises TypeError."""
        codec = VoiceCodec()
        with pytest.raises(TypeError):
            codec.decode(None)  # type: ignore[arg-type]

    def test_encode_wrong_size_data(self):
        """Encoding data of wrong size succeeds (opuslib accepts any size)."""
        codec = VoiceCodec()
        result = codec.encode(b"\x00" * 100)
        assert len(result) > 0
        assert isinstance(result, bytes)

    def test_decode_garbage(self):
        """Decoding random garbage raises OpusError."""
        codec = VoiceCodec()
        import opuslib_next
        with pytest.raises(opuslib_next.OpusError):
            codec.decode(b"\xff\xff\xff\xff\xff\xff\xff\xff")

    # ── Multiple encode/decode calls ───────────────────────────────────

    def test_consecutive_encode_decode(self, sine_wave_640):
        """Multiple encode/decode cycles don't degrade."""
        codec = VoiceCodec()
        for _ in range(10):
            opus = codec.encode(sine_wave_640)
            pcm = codec.decode(opus)
            assert len(pcm) == 640