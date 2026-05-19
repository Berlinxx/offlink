"""RoomController — handles /join, /leave, /status, /list commands."""

import logging

from offlink.services.room_service import RoomService

logger = logging.getLogger(__name__)


class RoomController:
    """Sub-controller for room lifecycle commands.

    Routes chat-style commands (``/join``, ``/leave``, ``/status``,
    ``/list``) to the underlying ``RoomService``.

    Usage::

        ctrl = RoomController(room_service)
        result = await ctrl.handle("/join", ["group-ride"])
        result = await ctrl.handle("/status", [])
    """

    def __init__(self, room_service: RoomService) -> None:
        """Initialise the room controller.

        Args:
            room_service: The active ``RoomService`` instance.
        """
        self._room = room_service

    async def handle(self, cmd: str, args: list[str]) -> dict:
        """Route a command to the appropriate room action.

        Args:
            cmd: The command string (e.g. ``"/join"``).
            args: Remaining tokens after the command.

        Returns:
            A dict with either ``{"status": ..., "message": ...}`` on
            success or ``{"error": ...}`` on failure.
        """
        try:
            if cmd == "/join":
                return await self._cmd_join(args)
            elif cmd == "/leave":
                return await self._cmd_leave()
            elif cmd == "/status":
                return self._cmd_status()
            elif cmd == "/list":
                return await self._cmd_list(args)
            else:
                return {"error": f"Unknown room command: {cmd}"}
        except Exception as e:
            logger.exception("RoomController error handling %s", cmd)
            return {"error": str(e)}

    # ------------------------------------------------------------------
    # Command implementations
    # ------------------------------------------------------------------

    async def _cmd_join(self, args: list[str]) -> dict:
        """Join (or create) a room.

        Usage: ``/join <room_name>``

        If the room does not exist, it is created and this peer becomes
        the HOTSPOT.  If the room already exists (discovered via mDNS),
        this peer joins as a CLIENT.

        Args:
            args: ``[room_name]``
        """
        if not args:
            return {"error": "Usage: /join <room_name>"}

        room_name = "_".join(args)

        if self._room.is_connected:
            return {
                "error": (
                    f"Already in room '{self._room.name}'. "
                    f"Use /leave first."
                ),
            }

        # Try to discover an existing room first.  If none found,
        # create one ourselves.
        try:
            await self._room.join_room(room_name)
            role = "CLIENT"
        except ConnectionError:
            # No hotspot found — create the room
            await self._room.create_room(room_name)
            role = "HOTSPOT"
        except Exception:
            logger.exception("Failed to join/create room %s", room_name)
            return {"error": f"Failed to join room '{room_name}'"}

        return {
            "status": "ok",
            "message": f"Joined room '{room_name}' as {role}",
            "room": room_name,
            "role": role,
        }

    async def _cmd_leave(self) -> dict:
        """Leave the current room.

        Usage: ``/leave``
        """
        if not self._room.is_connected:
            return {"error": "Not currently in a room"}

        room_name = self._room.name
        await self._room.leave_room()
        return {
            "status": "ok",
            "message": f"Left room '{room_name}'",
        }

    def _cmd_status(self) -> dict:
        """Show the current room status.

        Usage: ``/status``
        """
        members = self._room.get_members()
        return {
            "status": "ok",
            "connected": self._room.is_connected,
            "room": self._room.name,
            "role": self._room.my_role,
            "members": [
                {
                    "id": m.id,
                    "name": m.name,
                    "role": m.role.value if hasattr(m.role, "value") else str(m.role),
                    "status": m.status.value if hasattr(m.status, "value") else str(m.status),
                }
                for m in members
            ],
            "member_count": len(members),
        }

    async def _cmd_list(self, args: list[str]) -> dict:
        """List available rooms (discovered via mDNS).

        Usage: ``/list`` or ``/list --timeout <seconds>``

        Scans the local network for HOTSPOT services advertising rooms.
        Default discovery timeout is 5 seconds.
        """
        timeout = 5
        if args and args[0] == "--timeout" and len(args) >= 2:
            try:
                timeout = int(args[1])
            except ValueError:
                return {"error": f"Invalid timeout: {args[1]}"}

        try:
            services = await self._room._discovery.discover(timeout=timeout)
        except AttributeError:
            # If discovery is not directly accessible, try via the room
            # service's internal transport
            logger.warning("Cannot access room discovery directly")
            services = []

        rooms = []
        for svc in services:
            name = svc.get("name", "")
            host = svc.get("host", "")
            role = svc.get("role", "unknown")
            rooms.append({
                "name": name,
                "host": host,
                "role": role,
            })

        return {
            "status": "ok",
            "rooms": rooms,
            "count": len(rooms),
        }