"""mDNS discovery service for zero-config peer finding.

Uses zeroconf (python-zeroconf) to register and discover OffLink
peers on the local network via the ``_offlink._tcp.local.`` service type.

All public methods are async.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
from typing import Any, Optional

from zeroconf import ServiceStateChange, Zeroconf
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo, AsyncZeroconf

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SERVICE_TYPE = "_offlink._tcp.local."


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _decode_properties(raw: Optional[dict[Any, Any]]) -> dict[str, str]:
    """Decode zeroconf properties from bytes to plain strings.

    Zeroconf returns property keys and values as ``bytes``; this
    helper normalises them to ``str`` so callers don't have to deal
    with encoding details.
    """
    if raw is None:
        return {}
    decoded: dict[str, str] = {}
    for k, v in raw.items():
        sk = k.decode("utf-8") if isinstance(k, bytes) else str(k)
        sv = v.decode("utf-8") if isinstance(v, bytes) else str(v)
        decoded[sk] = sv
    return decoded


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


class DNSDiscovery:
    """mDNS discovery for OffLink peers.

    Typical usage::

        discovery = DNSDiscovery()

        # Register this peer as a hotspot
        await discovery.register("my-phone", "HOTSPOT", voice_port=5000, chat_port=5001)

        # Find other peers
        peers = await discovery.discover(timeout=5)

        # Or auto-detect whether we should be hotspot or client
        role = await discovery.auto_detect_role()

        # Clean up when done
        await discovery.close()
    """

    def __init__(self) -> None:
        # Lazy-created AsyncZeroconf (shared by register + discover)
        self._zc: Optional[AsyncZeroconf] = None
        # The registered service info (if any)
        self._info: Optional[AsyncServiceInfo] = None
        self._registered: bool = False

    # ------------------------------------------------------------------
    # Public methods
    # ------------------------------------------------------------------

    @staticmethod
    def get_local_ip() -> str:
        """Get the active interface IPv4 address.

        Uses the UDP connect trick to determine which local IP would
        be used to reach a public (dummy) address.  Falls back to
        ``socket.gethostbyname(socket.gethostname())`` if the connect
        fails (e.g. no network).
        """
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(0.1)
                s.connect(("10.255.255.255", 1))
                return s.getsockname()[0]
        except Exception:  # noqa: BLE001
            return socket.gethostbyname(socket.gethostname())

    async def register(
        self,
        name: str,
        role: str,
        voice_port: int,
        chat_port: int,
    ) -> None:
        """Register this peer as an OffLink mDNS service.

        Args:
            name: Human-readable peer name (e.g. ``"my-phone"``).
            role: ``"HOTSPOT"`` or ``"CLIENT"``.
            voice_port: Port the voice channel is listening on.
            chat_port: Port the chat channel is listening on.
        """
        local_ip = self.get_local_ip()
        properties: dict[str, str] = {
            "role": role,
            "name": name,
            "voice_port": str(voice_port),
            "chat_port": str(chat_port),
        }

        info = AsyncServiceInfo(
            type_=SERVICE_TYPE,
            name=f"{name}.{SERVICE_TYPE}",
            addresses=[local_ip],
            port=voice_port,
            properties=properties,
            server=f"{name}.local.",
        )

        zc = await self._ensure_zc()
        await zc.async_register_service(info)
        self._info = info
        self._registered = True

    async def discover(self, timeout: float = 5.0, manual_ip: Optional[str] = None) -> list[dict[str, Any]]:
        """Discover OffLink services on the local network.

        Args:
            timeout: Maximum number of seconds to wait for responses.
            manual_ip: If provided, bypasses mDNS and TCP-scans this IP
                on common ports (8888, 8889).

        Returns:
            A list of dictionaries, one per discovered peer, with keys:

            * **name** -- fully qualified service name
            * **host** -- server host name
            * **port** -- primary (voice) port
            * **role** -- ``"HOTSPOT"`` or ``"CLIENT"``
            * **voice_port** -- voice channel port (same as *port*)
            * **chat_port** -- chat channel port (from TXT properties)
            * **properties** -- full raw properties dict (string keys/values)
        """
        # Manual IP fallback: TCP scan common ports
        if manual_ip:
            return await self._tcp_scan_manual(manual_ip)

        # ── mDNS discovery ───────────────────────────────────────
        found_names: list[str] = []
        event = asyncio.Event()

        def _on_change(
            _zc: Zeroconf,
            _service_type: str,
            name: str,
            state_change: ServiceStateChange,
        ) -> None:
            if state_change == ServiceStateChange.Added and name not in found_names:
                found_names.append(name)
                event.set()

        try:
            raw_zc: Zeroconf = (await self._ensure_zc()).zeroconf
        except Exception as exc:
            logger.warning("Zeroconf init failed: %s", exc)
            logger.info("No peers found. Try specifying --host <IP> to connect manually.")
            return []

        browser = AsyncServiceBrowser(
            raw_zc,
            SERVICE_TYPE,
            handlers=[_on_change],
        )

        try:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(event.wait(), timeout=timeout)
        finally:
            await browser.async_cancel()

        # Resolve each discovered service to get full details.
        results: list[dict[str, Any]] = []
        for name in found_names:
            try:
                info = await raw_zc.async_get_service_info(SERVICE_TYPE, name)
            except Exception:  # noqa: BLE001
                continue
            if info is None:
                continue
            props = _decode_properties(info.properties)
            results.append(
                {
                    "name": info.name,
                    "host": info.server,
                    "port": info.port,
                    "role": props.get("role", "unknown"),
                    "voice_port": props.get("voice_port", str(info.port)),
                    "chat_port": props.get("chat_port", "0"),
                    "properties": props,
                },
            )

        if not results:
            logger.info(
                "No peers found via mDNS. "
                "Ensure the HOTSPOT peer is online and on the same network. "
                "Alternatively, connect manually via --host <IP> (ports 8888, 8889)."
            )

        return results

    # ------------------------------------------------------------------
    # Manual IP fallback
    # ------------------------------------------------------------------

    @staticmethod
    async def _tcp_scan_manual(ip: str) -> list[dict[str, Any]]:
        """TCP scan a manually specified IP for OffLink services.

        Tries common ports (8888, 8889) and returns a synthetic
        service entry if any port responds.
        """
        logger.info("Scanning manual IP %s for OffLink services...", ip)
        open_ports: list[int] = []
        for port in (8888, 8889):
            try:
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(ip, port),
                    timeout=3.0,
                )
                writer.close()
                await writer.wait_closed()
                open_ports.append(port)
            except (OSError, asyncio.TimeoutError):
                continue

        if not open_ports:
            logger.warning(
                "No OffLink service found at %s (scanned ports 8888, 8889). "
                "Check that the HOTSPOT peer is running on that address.",
                ip,
            )
            return []

        voice_port = str(8888 if 8888 in open_ports else open_ports[0])
        chat_port = str(8889 if 8889 in open_ports else open_ports[-1])

        logger.info("Discovered OffLink service at %s:%s (voice), %s (chat)", ip, voice_port, chat_port)
        return [
            {
                "name": f"manual-{ip}",
                "host": ip,
                "port": int(voice_port),
                "role": "HOTSPOT",
                "voice_port": voice_port,
                "chat_port": chat_port,
                "properties": {"role": "HOTSPOT", "source": "manual"},
            },
        ]

    async def auto_detect_role(
        self,
        ip: Optional[str] = None,
        timeout: float = 3.0,
    ) -> str:
        """Detect whether this instance should be a hotspot or client.

        Listens for OffLink services for *timeout* seconds.  If any
        existing server is found, returns ``"CLIENT"`` (this instance
        should connect to that hotspot).  Otherwise returns
        ``"HOTSPOT"`` (this instance should become the hotspot).

        Args:
            ip: If provided, bypasses mDNS and performs a manual TCP
                scan on this IP address instead.
            timeout: Seconds to listen before deciding.

        Returns:
            ``"CLIENT"`` or ``"HOTSPOT"``.
        """
        services = await self.discover(timeout=timeout, manual_ip=ip)
        return "CLIENT" if services else "HOTSPOT"

    async def unregister(self) -> None:
        """Unregister the previously registered service.

        Safe to call even if no service was registered.
        """
        if not self._registered or self._zc is None or self._info is None:
            return
        try:
            await self._zc.async_unregister_service(self._info)
        except Exception:  # noqa: BLE001
            pass
        self._registered = False
        self._info = None

    async def close(self) -> None:
        """Clean shutdown of the discovery service.

        Unregisters any registered service and closes the underlying
        zeroconf instance.  Safe to call multiple times.
        """
        await self.unregister()
        if self._zc is not None:
            try:
                await self._zc.async_close()
            except Exception:  # noqa: BLE001
                pass
            self._zc = None

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _ensure_zc(self) -> AsyncZeroconf:
        """Return the shared AsyncZeroconf instance, creating it lazily."""
        if self._zc is None:
            self._zc = AsyncZeroconf()
        return self._zc
