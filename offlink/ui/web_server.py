"""OffLink browser dashboard — aiohttp WebSocket server."""
import aiohttp
import json
import logging
from aiohttp import web

logger = logging.getLogger(__name__)


class WebServer:
    """Optional browser dashboard with WebSocket real-time updates.

    Usage:
        server = WebServer(host='127.0.0.1', port=8080)
        server.set_controllers(app_controller)
        await server.start()

    The server serves a static HTML dashboard at GET / and accepts
    WebSocket connections at /ws for bidirectional JSON messaging.
    """

    def __init__(self, host='127.0.0.1', port=8080):
        self.host = host
        self.port = port
        self._app = None
        self._runner = None
        self._site = None
        self._controller = None
        self._ws_clients: set = set()

    def set_controllers(self, controller):
        """Inject the app controller for command routing."""
        self._controller = controller

    async def start(self, host=None, port=None):
        """Start the aiohttp server.

        Args:
            host: Override default host (127.0.0.1).
            port: Override default port (8080).
        """
        if host:
            self.host = host
        if port:
            self.port = port

        self._app = web.Application()
        self._app.router.add_get('/', self._handle_index)
        self._app.router.add_get('/ws', self._handle_ws)

        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        logger.info('Web dashboard started on http://%s:%d', self.host, self.port)

    async def stop(self):
        """Gracefully shut down the server and disconnect all clients."""
        for ws in set(self._ws_clients):
            try:
                await ws.close()
            except Exception:
                pass
        self._ws_clients.clear()
        if self._runner:
            await self._runner.cleanup()
        logger.info('Web dashboard stopped')

    async def _handle_index(self, request):
        """Serve the static dashboard HTML."""
        return web.FileResponse('/home/offlink/offlink/ui/static/index.html')

    async def _handle_ws(self, request):
        """Handle WebSocket connections for real-time updates."""
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self._ws_clients.add(ws)
        logger.debug('WebSocket client connected (%d total)', len(self._ws_clients))
        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    data = json.loads(msg.data)
                    if self._controller:
                        cmd = data.get('cmd', '')
                        args = data.get('args', [])
                        result = await self._controller.handle_command(cmd, args)
                        await ws.send_json(result)
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    logger.warning('WebSocket error: %s', ws.exception())
                    break
        except Exception:
            pass
        finally:
            self._ws_clients.discard(ws)
            logger.debug('WebSocket client disconnected (%d remaining)', len(self._ws_clients))
        return ws

    async def broadcast(self, data: dict):
        """Send JSON update to all connected WebSocket clients.

        Args:
            data: Dictionary payload to serialise as JSON.
        """
        for ws in list(self._ws_clients):
            try:
                await ws.send_json(data)
            except Exception:
                self._ws_clients.discard(ws)