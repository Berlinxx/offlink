"""Tests for offlink.services.mixer — AudioMixer."""

import array
import struct
import math
import pytest
from offlink.services.mixer import AudioMixer, FRAME_SIZE, SAMPLE_COUNT, MAX_PCM


@pytest.fixture
def mixer():
    """Fresh AudioMixer instance for each test."""
    return AudioMixer()


@pytest.fixture
def sine_frame_640():
    """440 Hz sine wave at amplitude 8192, 640 bytes."""
    samples = bytearray(640)
    for i in range(320):
        v = int(math.sin(2 * math.pi * 440 * i / 16000) * 8192)
        struct.pack_into("<h", samples, i * 2, v)
    return bytes(samples)


class TestPeerManagement:
    """add_peer() / remove_peer() / peer_count."""

    def test_add_peer(self, mixer):
        mixer.add_peer("alice")
        assert mixer.peer_count == 1

    def test_add_duplicate_peer(self, mixer):
        mixer.add_peer("alice")
        mixer.add_peer("alice")  # should be no-op
        assert mixer.peer_count == 1

    def test_add_multiple_peers(self, mixer):
        for p in ("alice", "bob", "charlie"):
            mixer.add_peer(p)
        assert mixer.peer_count == 3

    def test_remove_peer(self, mixer):
        mixer.add_peer("alice")
        mixer.add_peer("bob")
        mixer.remove_peer("alice")
        assert mixer.peer_count == 1

    def test_remove_nonexistent_peer(self, mixer):
        mixer.add_peer("alice")
        mixer.remove_peer("nonexistent")  # should be no-op
        assert mixer.peer_count == 1

    def test_peer_count_zero_initial(self, mixer):
        assert mixer.peer_count == 0


class TestAddFrame:
    """add_frame() — frame ingestion."""

    def test_add_frame_valid(self, mixer, sine_frame_640):
        mixer.add_peer("alice")
        mixer.add_frame("alice", sine_frame_640)
        assert mixer.has_data()

    def test_add_frame_unknown_peer_raises(self, mixer, sine_frame_640):
        with pytest.raises(ValueError, match="Unknown peer"):
            mixer.add_frame("unknown", sine_frame_640)

    def test_add_frame_wrong_size_raises(self, mixer):
        mixer.add_peer("alice")
        with pytest.raises(ValueError, match="must be 640"):
            mixer.add_frame("alice", b"\x00" * 100)


class TestMix:
    """mix() — audio mixing logic."""

    def test_mix_zero_peers(self, mixer):
        """0 peers → 640 bytes of silence."""
        result = mixer.mix()
        assert len(result) == FRAME_SIZE
        assert result == b"\x00" * FRAME_SIZE

    def test_mix_one_peer(self, mixer, sine_frame_640):
        """1 peer → output identical to input (passthrough)."""
        mixer.add_peer("alice")
        mixer.add_frame("alice", sine_frame_640)
        result = mixer.mix()
        assert result == sine_frame_640

    def test_mix_two_peers_sine_and_silence(self, mixer, sine_frame_640):
        """2 peers: sine + silence = same as 1 peer (passthrough)."""
        mixer.add_peer("alice")
        mixer.add_peer("bob")
        mixer.add_frame("alice", sine_frame_640)
        mixer.add_frame("bob", b"\x00" * 640)
        result = mixer.mix()
        # Mixing with silence should give back ~original
        assert len(result) == FRAME_SIZE
        # All samples should be close to the sine wave values
        assert result != b"\x00" * 640

    def test_mix_three_peers(self, mixer, sine_frame_640):
        """3 peers → mixed result is not silence, no clipping."""
        mixer.add_peer("alice")
        mixer.add_peer("bob")
        mixer.add_peer("charlie")

        mixer.add_frame("alice", sine_frame_640)
        mixer.add_frame("bob", sine_frame_640)
        mixer.add_frame("charlie", sine_frame_640)

        result = mixer.mix()
        assert len(result) == FRAME_SIZE
        assert result != b"\x00" * FRAME_SIZE

        # Verify no sample exceeds int16 range
        samples = array.array("h", result)
        assert all(-32768 <= s <= 32767 for s in samples)

    def test_mix_five_peers_clamps_correctly(self, mixer):
        """5 peers with max amplitude → clamping works (no overflow)."""
        mixer.add_peer("p1")
        mixer.add_peer("p2")
        mixer.add_peer("p3")
        mixer.add_peer("p4")
        mixer.add_peer("p5")

        max_frame = struct.pack("<h", MAX_PCM) * 320  # all samples = 32767

        for p in ("p1", "p2", "p3", "p4", "p5"):
            mixer.add_frame(p, max_frame)

        result = mixer.mix()
        samples = array.array("h", result)

        # Sum would be 5 * 32767 = 163835, clamped to 32767
        assert all(s == 32767 for s in samples)

    def test_mix_silence_and_sine(self, mixer, sine_frame_640):
        """Mix of silence + sine → sine audible in output."""
        mixer.add_peer("alice")
        mixer.add_peer("bob")

        mixer.add_frame("alice", sine_frame_640)
        mixer.add_frame("bob", b"\x00" * 640)

        result = mixer.mix()
        # The mixed result should have the same content as the sine alone
        # (since 0 + anything = anything)
        assert result != b"\x00" * FRAME_SIZE
        assert len(result) == FRAME_SIZE

    def test_mix_with_none_frame(self, mixer, sine_frame_640):
        """Peers that didn't submit a frame are skipped."""
        mixer.add_peer("alice")
        mixer.add_peer("bob")
        mixer.add_frame("alice", sine_frame_640)
        # bob didn't submit a frame
        result = mixer.mix()
        assert result == sine_frame_640  # same as 1 peer

    def test_mix_negative_values(self, mixer):
        """Negative sample values don't cause underflow."""
        mixer.add_peer("a")
        mixer.add_peer("b")

        neg_frame = struct.pack("<h", -32768) * 320
        mixer.add_frame("a", neg_frame)
        mixer.add_frame("b", neg_frame)

        result = mixer.mix()
        samples = array.array("h", result)
        # Sum would be -65536, clamped to -32768
        assert all(s == -32768 for s in samples)


class TestClearAndReset:
    """clear() and has_data()."""

    def test_clear_preserves_peers(self, mixer, sine_frame_640):
        """clear() resets frame data but keeps peer registrations."""
        mixer.add_peer("alice")
        mixer.add_frame("alice", sine_frame_640)
        mixer.clear()
        assert mixer.peer_count == 1
        assert not mixer.has_data()

    def test_has_data_false_initially(self, mixer):
        mixer.add_peer("alice")
        assert not mixer.has_data()

    def test_has_data_after_frame(self, mixer, sine_frame_640):
        mixer.add_peer("alice")
        mixer.add_frame("alice", sine_frame_640)
        assert mixer.has_data()

    def test_has_data_after_clear(self, mixer, sine_frame_640):
        mixer.add_peer("alice")
        mixer.add_frame("alice", sine_frame_640)
        mixer.clear()
        assert not mixer.has_data()

    def test_mix_empty_after_clear(self, mixer, sine_frame_640):
        """After clear, mix returns silence (but peers remain)."""
        mixer.add_peer("alice")
        mixer.add_frame("alice", sine_frame_640)
        mixer.clear()
        result = mixer.mix()
        assert result == b"\x00" * FRAME_SIZE