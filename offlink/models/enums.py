"""OffLink enumerations"""
from enum import Enum, auto


class PeerRole(Enum):
    HOTSPOT = "hotspot"
    CLIENT = "client"


class ConnState(Enum):
    ONLINE = "online"
    OFFLINE = "offline"
    RECONNECTING = "reconnecting"


class MsgType(Enum):
    TEXT = "text"
    STATUS = "status"
    CALL_INVITE = "call_invite"
    CALL_ANSWER = "call_answer"
    CALL_HANGUP = "call_hangup"
    MUTE = "mute"
    PEER_LIST = "peer_list"


class CallState(Enum):
    IDLE = "idle"
    RINGING = "ringing"
    CONNECTED = "connected"
    ENDED = "ended"
