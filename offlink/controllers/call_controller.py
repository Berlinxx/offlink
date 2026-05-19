"""CallController — handles /call, /hangup, /mute, /answer, /status commands."""

import logging

from offlink.services.call_service import CallService
from offlink.services.room_service import RoomService

logger = logging.getLogger(__name__)


class CallController:
    """Sub-controller for voice call commands.

    Routes chat-style commands (``/call``, ``/hangup``, ``/mute``,
    ``/answer``, ``/status``) to the underlying ``CallService``.

    Usage::

        ctrl = CallController(call_service, room_service)
        result = await ctrl.handle("/call", ["rider2"])
        result = await ctrl.handle("/hangup", [])
    """

    def __init__(
        self,
        call_service: CallService,
        room_service: RoomService,
    ) -> None:
        """Initialise the call controller.

        Args:
            call_service: The active ``CallService`` instance.
            room_service: The active ``RoomService`` instance (used to
                enumerate available peers).
        """
        self._call = call_service
        self._room = room_service

    async def handle(self, cmd: str, args: list[str]) -> dict:
        """Route a command to the appropriate call action.

        Args:
            cmd: The command string (e.g. ``"/call"``).
            args: Remaining tokens after the command.

        Returns:
            A dict with either ``{"status": ..., "message": ...}`` on
            success or ``{"error": ...}`` on failure.
        """
        try:
            if cmd == "/call":
                return await self._cmd_call(args)
            elif cmd == "/hangup":
                return await self._cmd_hangup()
            elif cmd == "/mute":
                return await self._cmd_mute(args)
            elif cmd == "/answer":
                return await self._cmd_answer()
            elif cmd == "/status":
                return self._cmd_status()
            else:
                return {"error": f"Unknown call command: {cmd}"}
        except Exception as e:
            logger.exception("CallController error handling %s", cmd)
            return {"error": str(e)}

    # ------------------------------------------------------------------
    # Command implementations
    # ------------------------------------------------------------------

    async def _cmd_call(self, args: list[str]) -> dict:
        """Initiate a call to one or more peers by name.

        Usage: ``/call [peer_name ...]``

        If no names are given and the room has members, calls everyone
        connected to the room.
        """
        if not args:
            # Call all known peers
            members = self._room.get_members()
            if not members:
                return {"error": "No peers to call. Use /join or specify names."}
            peer_ids = [m.id for m in members]
        else:
            peer_ids = []
            for name in args:
                peer = self._room.get_peer(name)
                if peer is None:
                    return {"error": f"Unknown peer: {name}"}
                peer_ids.append(peer.id)

        await self._call.start_call(peer_ids)
        return {
            "status": "ok",
            "message": f"Calling {len(peer_ids)} peer(s)",
        }

    async def _cmd_hangup(self) -> dict:
        """End the current call.

        Usage: ``/hangup``
        """
        if not self._call.is_in_call:
            return {"error": "No active call to hang up"}
        await self._call.hangup()
        return {"status": "ok", "message": "Call ended"}

    async def _cmd_mute(self, args: list[str]) -> dict:
        """Mute or unmute the local microphone.

        Usage: ``/mute [on|off]``

        Defaults to ``on`` if no argument is given.
        """
        on = True
        if args:
            val = args[0].lower()
            if val in ("off", "false", "0"):
                on = False
            elif val in ("on", "true", "1"):
                on = True
            else:
                return {"error": f"Invalid mute value: {val}. Use on/off."}

        await self._call.mute(on)
        state = "muted" if on else "unmuted"
        return {"status": "ok", "message": f"Microphone {state}"}

    async def _cmd_answer(self) -> dict:
        """Answer an incoming call.

        Usage: ``/answer``
        """
        await self._call.answer_call()
        return {"status": "ok", "message": "Call answered"}

    def _cmd_status(self) -> dict:
        """Show the current call state.

        Usage: ``/status``
        """
        return {
            "status": "ok",
            "state": self._call.state.value,
            "in_call": self._call.is_in_call,
            "muted": self._call.muted,
        }