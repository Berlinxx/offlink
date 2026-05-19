"""Peer model"""
from dataclasses import dataclass, field
from offlink.models.enums import PeerRole, ConnState
import uuid


@dataclass
class Peer:
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    name: str = ""
    ip: str = "0.0.0.0"
    voice_port: int = 8888
    chat_port: int = 8889
    role: PeerRole = PeerRole.CLIENT
    status: ConnState = ConnState.OFFLINE
    signal_dbm: int = -50
    last_seen: float = 0.0
    audio_level: float = 0.0

    def __post_init__(self):
        if not self.name:
            self.name = f"rider-{self.id[:8]}"
