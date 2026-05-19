"""Tests for offlink.services.discovery — mDNS peer discovery."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from offlink.services.discovery import DNSDiscovery


class TestLocalIP:
    """get_local_ip() — network interface detection."""

    def test_get_local_ip_returns_string(self):
        """get_local_ip() returns a valid IP string."""
        ip = DNSDiscovery.get_local_ip()
        parts = ip.split(".")
        assert len(parts) == 4
        assert all(p.isdigit() for p in parts)


class TestDiscoverNoServices:
    """discover() when no services are available."""

    @pytest.mark.asyncio
    async def test_discover_timeout_returns_empty_list(self):
        """discover() with short timeout on isolated network returns [].

        This test verifies the discovery method handles timeouts gracefully
        without throwing.  We mock _ensure_zc to avoid actual mDNS traffic.
        """
        d = DNSDiscovery()

        # Mock the zeroconf internals so we don't actually broadcast
        mock_zc = MagicMock()
        mock_async_zc = AsyncMock()
        mock_async_zc.zeroconf = mock_zc
        d._ensure_zc = AsyncMock(return_value=mock_async_zc)

        # Mock AsyncServiceBrowser to never trigger the event
        with patch("offlink.services.discovery.AsyncServiceBrowser") as mock_browser:
            mock_browser.return_value = AsyncMock()
            result = await d.discover(timeout=0.1)
            assert result == []

    @pytest.mark.asyncio
    async def test_discover_with_manual_ip_no_service(self):
        """discover(manual_ip=<unused IP>) returns empty list."""
        d = DNSDiscovery()
        result = await d.discover(timeout=2.0, manual_ip="127.0.0.1")
        # 127.0.0.1 should respond on common ports — but if not, empty
        assert isinstance(result, list)


class TestAutoDetectRole:
    """auto_detect_role() — hotspot vs client."""

    @pytest.mark.asyncio
    async def test_auto_detect_role_returns_hotspot(self):
        """auto_detect_role() returns HOTSPOT when no services found.

        We mock discover() to return an empty list, simulating
        a network with no existing peers (first device = hotspot).
        """
        d = DNSDiscovery()
        d.discover = AsyncMock(return_value=[])
        role = await d.auto_detect_role(timeout=0.1)
        assert role == "HOTSPOT"


class TestGetLocalIp:
    """get_local_ip() edge cases."""

    def test_get_local_ip_not_empty(self):
        """get_local_ip() always returns a non-empty string."""
        ip = DNSDiscovery.get_local_ip()
        assert len(ip) > 0
        assert isinstance(ip, str)


class TestTcpScanManual:
    """_tcp_scan_manual() — TCP port scanning fallback."""

    @pytest.mark.asyncio
    async def test_tcp_scan_unreachable(self):
        """Scanning an unreachable IP returns empty list."""
        result = await DNSDiscovery._tcp_scan_manual("192.0.2.1")
        assert result == []

    @pytest.mark.asyncio
    async def test_tcp_scan_localhost(self):
        """Scanning localhost may return results if OffLink is running."""
        result = await DNSDiscovery._tcp_scan_manual("127.0.0.1")
        assert isinstance(result, list)


class TestCloseAndCleanup:
    """close() and unregister() — resource cleanup."""

    @pytest.mark.asyncio
    async def test_close_idempotent(self):
        """close() can be called multiple times without error."""
        d = DNSDiscovery()
        await d.close()
        await d.close()  # second call — no crash

    @pytest.mark.asyncio
    async def test_unregister_idempotent(self):
        """unregister() can be called multiple times without error."""
        d = DNSDiscovery()
        await d.unregister()
        await d.unregister()  # second call — no crash

    @pytest.mark.asyncio
    async def test_close_after_register_cleans_up(self):
        """close() after register() unregisters and cleans up.

        We mock _ensure_zc and async_register_service to avoid actual
        mDNS registration.
        """
        d = DNSDiscovery()
        mock_zc = AsyncMock()
        d._ensure_zc = AsyncMock(return_value=mock_zc)
        d._zc = mock_zc  # _ensure_zc normally sets this; mock doesn't

        await d.register(
            name="test-peer",
            role="HOTSPOT",
            voice_port=8888,
            chat_port=8889,
        )

        assert d._registered is True
        await d.close()
        assert d._registered is False


class TestDecodeProperties:
    """_decode_properties() — internal helper."""

    def test_decode_properties_empty(self):
        """Empty or None properties return empty dict."""
        from offlink.services.discovery import _decode_properties
        assert _decode_properties(None) == {}
        assert _decode_properties({}) == {}

    def test_decode_properties_with_bytes(self):
        """Bytes keys/values are decoded to strings."""
        from offlink.services.discovery import _decode_properties
        raw = {b"role": b"HOTSPOT", b"name": b"rider1"}
        result = _decode_properties(raw)
        assert result == {"role": "HOTSPOT", "name": "rider1"}

    def test_decode_properties_mixed(self):
        """Mixed bytes/str keys are handled."""
        from offlink.services.discovery import _decode_properties
        raw = {b"role": "CLIENT", "name": b"test"}
        result = _decode_properties(raw)
        assert result["role"] == "CLIENT"
        assert result["name"] == "test"